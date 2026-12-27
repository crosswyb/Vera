"""Exercise real coordinator tasks, HTTP, subprocess cancellation and the isolated vault.
Workers return synthetic observations. Model quality has separate real CoreML checks.
"""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlparse


class LoopbackThreadingHTTPServer(ThreadingHTTPServer):
    request_queue_size = 128

    def server_bind(self):
        # Avoid macOS reverse-DNS stalls on 1.0.0.127.in-addr.arpa inside HTTPServer.server_bind().
        socketserver.TCPServer.server_bind(self)
        self.server_name = "127.0.0.1"
        self.server_port = self.server_address[1]

NATIVE = Path(__file__).resolve().parents[1]
SAMPLE = "a" * 32
PROFILE = "b" * 32
WORKER = r"""
import json, os, signal, sys, time
from pathlib import Path
assert "SECRET_API_KEY_LEAK_PROBE" not in os.environ, "host secret leaked into SpeakerWorker environment"
root = Path(os.environ["FIXTURE_DIR"])
if "--utility-session" in sys.argv and os.environ.get("UTILITY_MODE") == "1":
    print(json.dumps({"type": "ready", "protocol": 1}), flush=True)
    with (root / "utility_pids.log").open("a") as f:
        f.write(f"{os.getpid()}\n")
    crash_target = int(os.environ.get("UTILITY_CRASH_ON_REQ", "0"))
    req_idx = 0
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        req = json.loads(line)
        if req.get("cmd") == "shutdown" or req.get("mode") == "shutdown":
            print(json.dumps({"ok": True, "status": "shutdown"}), flush=True)
            sys.exit(0)
        req_idx += 1
        with (root / "utility_requests.log").open("a") as f:
            f.write(json.dumps({"pid": os.getpid(), "req_idx": req_idx, "request_id": req.get("request_id")}) + "\n")
        if crash_target > 0 and req_idx == crash_target and not (root / "utility_crashed_once").exists():
            (root / "utility_crashed_once").touch()
            os.kill(os.getpid(), signal.SIGKILL)
        delay = float(os.environ.get("DELAY_embed_cut", "0"))
        if delay > 0:
            time.sleep(delay)
        out = dict(
            ok=True,
            request_id=req.get("request_id"),
            embedding=[0.125] * 256,
            voiced_ms=3100,
            engine_ms=5,
            model_generation="C01E0001-7EAB-44F3-B082-000000008201",
        )
        print(json.dumps(out), flush=True)
    sys.exit(0)
if "--live-session" in sys.argv:
    first = json.loads(sys.stdin.readline())
    assert first["mode"] == "live_session"
    with (root / "live_pids.log").open("a") as f:
        f.write(f"{os.getpid()}\n")
    ready_delay = float(os.environ.get("LIVE_READY_DELAY", "0"))
    if ready_delay > 0:
        time.sleep(ready_delay)
    print('{"type":"ready"}', flush=True)
    buffered = []
    flushed = False
    counts = {}

    def reply(cmd, **extra):
        result = dict(request_id=cmd["request_id"], segment_id=cmd["segment_id"],
                      start_ms=cmd["start_ms"], end_ms=cmd["end_ms"], revision=cmd["revision"],
                      quality="speech", group="g1", embedding=[0.5]*256, voiced_ms=3100)
        result.update(extra)
        print(json.dumps(dict(type="segment_result", result=result)), flush=True)

    for line in sys.stdin:
        cmd = json.loads(line)
        if cmd["cmd"] == "stop":
            break
        if cmd["cmd"] in ("flush", "update_anchored_groups"):
            if cmd["cmd"] == "flush":
                flushed = True
            with (root / "control_commands").open("a") as f:
                f.write(json.dumps(cmd) + "\n")
            continue
        with (root / "commands").open("a") as f:
            f.write(json.dumps({**cmd, "ts": time.monotonic()}) + "\n")
        seg_id = cmd.get("segment_id")
        if seg_id in ("seg_deferred", "seg_sys_far", "seg_sleeping", "seg_inflight", "seg_revoked"):
            counts[seg_id] = counts.get(seg_id, 0) + 1
            if flushed:
                reply(cmd)
            else:
                if seg_id == "seg_inflight":
                    (root / "inflight_started").touch()
                    time.sleep(0.16)
                reply(cmd, quality="unresolved", group=None, embedding=None, voiced_ms=0,
                      retryable=True, retry_reason="masks_incomplete")
                if seg_id == "seg_deferred" and counts[seg_id] >= 4:
                    (root / "deferred_exhausted").touch()
                elif seg_id == "seg_sys_far" and counts[seg_id] >= 4:
                    (root / "sys_far_exhausted").touch()
                elif seg_id == "seg_sleeping" and counts[seg_id] == 1:
                    (root / "sleeping_first_replied").touch()
                elif seg_id == "seg_revoked" and counts[seg_id] == 1:
                    (root / "revoked_first_replied").touch()
            continue
        if seg_id == "aba":
            buffered.append(cmd)
            if len(buffered) == 3:
                reply(cmd, request_id=None)
                reply(cmd, segment_id="other")
                reply(cmd, start_ms=999)
                reply(cmd, revision=1)
                for prior in reversed(buffered):
                    reply(prior)
                reply(cmd)
        if cmd["segment_id"] == "rejected":
            reply(cmd)
        if cmd["segment_id"] == "delayed":
            time.sleep(.35)
            reply(cmd)
    sys.exit(0)
request = json.load(sys.stdin)
mode = request["mode"]
(root / mode).write_text(str(os.getpid()))
(root / f"{mode}_req.json").write_text(json.dumps(request))
time.sleep(float(os.environ["DELAY_" + mode]))
if mode == "embed_cut":
    v = [0.0] * 256
    v[0] = 1.0
    out = dict(embedding=v, voiced_ms=3100, model_generation="C01E0001-7EAB-44F3-B082-000000008201")
else:
    if os.environ.get("GROUP_QUERY_MODE") == "group_queries":
        q1 = [0.0] * 256; q1[0] = 1.0
        q2 = [0.0] * 256; q2[0] = 1.0
        out = dict(
            segments=[
                dict(segment_id="s1", group="g1", quality="speech", voiced_ms=3100),
                dict(segment_id="s2", group="g2", quality="speech", voiced_ms=3100),
            ],
            group_queries={"g1": q1, "g2": q2},
        )
    elif os.environ.get("GROUP_QUERY_MODE") == "legacy_embeddings":
        q1 = [0.0] * 256; q1[0] = 1.0
        out = dict(
            segments=[
                dict(segment_id="s1", group="g1", quality="speech", voiced_ms=3100, embedding=q1),
                dict(segment_id="s2", group="g2", quality="speech", voiced_ms=3100, embedding=q1),
            ],
        )
    else:
        out = dict(segments=[dict(segment_id="one", group="g1", quality="speech", voiced_ms=3100)])
print(json.dumps(dict(ok=True, **out)))
"""


def compile_fixture(folder):
    source = NATIVE / "Sources" / "DesktopHost"
    (folder / "SpeakerWorker").write_text("#!" + sys.executable + "\n" + WORKER)
    (folder / "SpeakerWorker").chmod(0o700)
    coordinator = folder / "Coordinator.swift"
    coordinator.write_text((source / "SpeakerLocalCoordinator.swift").read_text() + "\n" +
                           (NATIVE / "scripts/SpeakerCoordinatorSmoke.swift").read_text())
    # The compiled binary must outlive its build shell. In bypass mode keep
    # the private cache alongside this fixture until the Python runner exits.
    build_env = os.environ.copy()
    if build_env.get("VERA_NO_SMOKE_CACHE") == "1":
        build_env.update(VERA_NO_SMOKE_CACHE="0", VERA_SMOKE_CACHE_DIR=str(folder / "build"))
    cached = subprocess.check_output([
        "/bin/zsh", "-c",
        'set -euo pipefail; source "$1/scripts/_smoke_cache.sh"; '
        'vera_ensure_audiocore "$1"; vera_ensure_speaker_vault_obj "$1"; vera_ensure_speaker_matcher_obj "$1" ""; '
        'vera_build_cached_bin "SpeakerCoordinatorSmoke" 1 "" "" '
        '--objs "$VERA_SPEAKER_VAULT_OBJ" "$VERA_SPEAKER_MATCHER_OBJ" '
        '--compile "$2" '
        '--peers "$1/Sources/DesktopHost/SpeakerVault.swift" "$1/Sources/DesktopHost/SpeakerMatcher.swift"; '
        'print -r -- "$VERA_CACHED_BIN"',
        "_", str(NATIVE), str(coordinator),
    ], env=build_env, text=True).strip().splitlines()[-1]
    os.symlink(cached, folder / "Smoke")


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        state = self.server.state
        url = urlparse(self.path)
        data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        assert self.headers["X-Vera-Speaker-Local-Token"] == "fixture"
        assert "embedding" not in str(data) and "templates" not in str(data)
        sample = dict(sample_id=SAMPLE, profile_id=PROFILE, sample_version=1, start_ms=0, end_ms=3200,
                      audio_path="sample.caf", audio_identity=state["identity"])
        if url.path.endswith("/live-segment"):
            state["calls"].append(data)
            if data["segment_id"] == "delayed":
                time.sleep(.35)
                state["http_ok"] = True
            reply = dict(
                accepted=data["segment_id"] != "rejected",
                anchored_groups=["g9"] if data["segment_id"] == "delayed" else [],
            )
        elif url.path.endswith("/vault-health"):
            state.setdefault("vault_health", []).append(data)
            if "health_release" in state:
                state["health_release"].wait(timeout=5)
            reply = dict(ok=True)
        elif url.path.endswith("/live-config"):
            state["config_started"] = True
            if state.get("mode") == "poll_resilience":
                sid = {
                    "transient": "ls_9_0123456789ab",
                    "normal_disable": "ls_10_0123456789ab",
                    "auth_401": "ls_11_0123456789ab",
                    "auth_403": "ls_12_0123456789ab",
                }[state["phase"]]
                reply = dict(enabled=True, live_session_id=sid, match_enabled=True,
                             project_id="project", owner_id="owner", active_samples=[], match_snapshot_digest="fixture")
            else:
                if "allocate_session=1" in url.query:
                    (state["root"] / "allocation-started").touch()
                time.sleep(.5)
                reply = dict(enabled=True, live_session_id="ls_1_0123456789ab", match_enabled=True,
                             project_id="p", owner_id="o", active_samples=[], match_snapshot_digest="fixture")
                if "allocate_session=1" in url.query:
                    reply["live_session_id"] = "provisional" if "invalid" in url.query else "ls_5_0123456789ab"
        elif url.path.endswith("/live-boundary"):
            state["closed"].append(data["live_session_id"])
            if state.get("mode") == "parallel_attach":
                assert (data["capture_epoch"], data["live_session_id"]) in {
                    ("e_par", "ls_41_0123456789ab"), ("e_cancel", "ls_42_0123456789ab")
                }
                (state["root"] / ("closed-" + data["live_session_id"])).touch()
            reply = dict(accepted=True)
        elif url.path.endswith("/pending"):
            state["polls"].append(time.monotonic())
            if state.pop("fail_next_poll", False):
                self.send_error(503)
                return
            if state.get("mode") == "poll_resilience":
                idx = state["poll_count"]
                state["poll_count"] = idx + 1
                if state["phase"] == "transient":
                    if idx in (1, 2, 4, 5, 6):
                        self.send_error(503)
                        return
                    reply = dict(
                        feature_enabled=True,
                        project_id="project",
                        owner_id="owner",
                        active_live_sessions={
                            "m": {
                                "session_id": "ls_9_0123456789ab",
                                "match_enabled": True,
                                "match_snapshot_digest": "fixture",
                            }
                        },
                        enrollments=[],
                        analyses=[],
                        removals=[],
                    )
                elif state["phase"] == "auth_401":
                    state["auth_401_polls"] = state.get("auth_401_polls", 0) + 1
                    self.send_error(401)
                    return
                elif state["phase"] == "auth_403":
                    state["auth_403_polls"] = state.get("auth_403_polls", 0) + 1
                    self.send_error(403)
                    return
                else:
                    reply = dict(
                        feature_enabled=False,
                        project_id="project",
                        owner_id="owner",
                        active_live_sessions={},
                        enrollments=[],
                        analyses=[],
                        removals=[],
                    )
            else:
                if "heartbeat_job_id=offline" in url.query and "claim_token=lease" in url.query:
                    state["heartbeats"].append(time.monotonic())
                job = dict(job_id="offline", meeting_id="m")
                active = not state["disabled"]
                if "enroll_queue" in state:
                    pending_enrolls = list(state["enroll_queue"]) if active else []
                else:
                    pending_enrolls = [sample] if active and not state["receipt"] else []
                can_analyze = active and state["offline"] and not state["claimed"] and (
                    not state.get("group_query_test") or state["receipt"] is not None
                )
                reply = dict(feature_enabled=active, project_id="project", owner_id="owner",
                             enrollments=pending_enrolls,
                             active_analysis_job_id="offline" if active and state["claimed"] else None,
                             active_claim_token="lease" if active and state["claimed"] else None,
                             analyses=[job] if can_analyze else [],
                             removals=[])
                if state.get("withdrawn"):
                    reply.update(enrollments=[], vault_cohort_digest="after-withdrawal", active_samples=[
                        dict(profile_id=PROFILE, sample_id="c" * 32, physical_version=1,
                             model_generation="C01E0001-7EAB-44F3-B082-000000008201")])
                if state["mode"] == "stale_queue" and len(state["polls"]) <= 2:
                    index = len(state["polls"])
                    (state["root"] / f"poll-{index}").touch()
                    wait_until((state["root"] / f"release-{index}").exists, 6, "poll not released")
        elif url.path.endswith("/claim"):
            state["claimed"] = True
            if state.get("group_query_test"):
                reply = dict(
                    claim_token="lease",
                    match_enabled=True,
                    match_snapshot_digest="digest-gq-1",
                    active_samples=[dict(
                        profile_id=PROFILE,
                        sample_id=SAMPLE,
                        physical_version=1,
                        model_generation="C01E0001-7EAB-44F3-B082-000000008201",
                    )],
                    rejected_by_segment={"s2": [PROFILE]},
                    tracks=[dict(
                        audio_path="sample.caf",
                        audio_identity=state["identity"],
                        source="microphone",
                        epoch="e",
                        segments=[
                            dict(segment_id="s1", start_ms=0, end_ms=3200),
                            dict(segment_id="s2", start_ms=3200, end_ms=6400),
                        ],
                    )],
                )
            else:
                reply = dict(claim_token="lease", match_enabled=False, tracks=[
                    dict(audio_path="sample.caf", audio_identity=state["identity"], source="microphone", epoch="e",
                         segments=[dict(segment_id="one", start_ms=0, end_ms=3200)])])
        elif url.path.endswith("/complete"):
            state["complete"] = data
            reply = dict(ok=True)
        elif url.path.endswith("/receipt"):
            state["receipt"] = data
            if "enroll_queue" in state and state["enroll_queue"]:
                state.setdefault("receipts", []).append(data)
                state["enroll_queue"].pop(0)
                reply = dict(state="active")
            elif state["mode"] == "lost":
                self.close_connection = True
                return
            elif state["mode"] == "staged":
                state["disabled"] = True
                time.sleep(1.6)
                self.send_error(409)
                return
            else:
                reply = dict(state="active")
        elif url.path.endswith("/status"):
            state["checked"] = True
            reply = dict(state="inactive" if state["disabled"] else "active" if state["receipt"] else "pending")
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        try:
            self.wfile.write(json.dumps(reply).encode())
        except BrokenPipeError:
            pass

    do_POST = do_GET


def wait_until(check, limit, failure):
    deadline = time.monotonic() + limit
    while not check():
        if time.monotonic() >= deadline:
            raise AssertionError(failure)
        time.sleep(.025)


SPEAKER_MODEL_FILES = {
    "ls_eend_dih3_step.mlmodelc/analytics/coremldata.bin": 243,
    "ls_eend_dih3_step.mlmodelc/coremldata.bin": 742,
    "ls_eend_dih3_step.mlmodelc/metadata.json": 6_509,
    "ls_eend_dih3_step.mlmodelc/model.mil": 178_782,
    "ls_eend_dih3_step.mlmodelc/weights/weight.bin": 44_395_136,
    "FBank.mlmodelc/analytics/coremldata.bin": 243,
    "FBank.mlmodelc/coremldata.bin": 853,
    "FBank.mlmodelc/metadata.json": 3_409,
    "FBank.mlmodelc/model.mil": 15_667,
    "FBank.mlmodelc/weights/weight.bin": 1_776_896,
    "Embedding.mlmodelc/analytics/coremldata.bin": 243,
    "Embedding.mlmodelc/coremldata.bin": 704,
    "Embedding.mlmodelc/metadata.json": 2_818,
    "Embedding.mlmodelc/model.mil": 78_432,
    "Embedding.mlmodelc/weights/weight.bin": 13_412_288,
}


def seed_isolated_speaker_models(state_root: Path) -> None:
    """Populate sparse 0600 files + manifest-receipt.json under <state_root>/Models/SpeakerModels-v1."""
    models_dir = state_root / "Models" / "SpeakerModels-v1"
    models_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(models_dir, 0o700)
    for rel_path, byte_size in SPEAKER_MODEL_FILES.items():
        target = models_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(target.parent, 0o700)
        fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            os.ftruncate(fd, byte_size)
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
    receipt = {
        "modelID": "SpeakerModels-v1",
        "lseendRevision": "28ce1b1f8ef186729df63b3886fbaae7bc10c4a1",
        "community1Revision": "7eab74f3463c736418d0eb10296261ae581146c9",
        "totalBytes": sum(SPEAKER_MODEL_FILES.values()),
        "verifiedAt": 1_700_000_000.0,
        "files": SPEAKER_MODEL_FILES,
    }
    receipt_path = models_dir / "manifest-receipt.json"
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    os.chmod(receipt_path, 0o600)


@contextmanager
def run_fixture(folder, mode, cut_seconds=20, analyze_seconds=20, disabled=False, extra_env=None, group_query_test=False):
    root = folder / mode
    root.mkdir()
    seed_isolated_speaker_models(root)
    audio = root / "sample.caf"
    audio.write_bytes(b"isolated fixture")
    st = audio.stat()
    state = dict(root=root, polls=[], heartbeats=[], receipt=None, claimed=False, disabled=disabled, checked=False,
                 mode=mode, complete=None, identity=[st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns],
                 offline=mode in {"cancel", "slow"} or group_query_test,
                 group_query_test=group_query_test)
    with LoopbackThreadingHTTPServer(("127.0.0.1", 0), Fixture) as service:
        service.state = state
        threading.Thread(target=service.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        env = dict(os.environ, FIXTURE_DIR=str(root), VERA_WORKBENCH_STATE_DIR=str(root),
                   DELAY_embed_cut=str(cut_seconds), DELAY_analyze_file=str(analyze_seconds),
                   SECRET_API_KEY_LEAK_PROBE="synthetic-secret-must-not-leak")
        if extra_env:
            env.update(extra_env)
        env.pop("VERA_SPEAKER_MODELS_DIR", None)
        args = ["--r4-poll-race"] if mode == "stale_queue" else []
        process = subprocess.Popen([folder / "Smoke", root, str(service.server_port), *args], env=env,
                                   start_new_session=True)
        try:
            yield root, state
        finally:
            if mode == "stale_queue":
                for index in (1, 2):
                    (root / f"release-{index}").touch()
            if "health_release" in state:
                state["health_release"].set()
            (root / "finish").touch()
            try:
                assert process.wait(timeout=4) == 0
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, 15)
                process.wait(timeout=4)
                raise
            finally:
                service.shutdown()
                try:
                    os.killpg(process.pid, 15)
                except ProcessLookupError:
                    pass


def running(marker):
    if not marker.exists():
        return False
    try:
        os.kill(int(marker.read_text()), 0)
        return True
    except ProcessLookupError:
        return False


def check_control(folder, long):
    with run_fixture(folder, "cancel") as (root, state):
        workers = [root / "embed_cut", root / "analyze_file"]
        wait_until(lambda: all(map(running, workers)), 4, "enrollment blocked analysis startup")
        time.sleep(3 if long else .1)
        start = time.monotonic()
        state["disabled"] = True
        wait_until(lambda: not any(map(running, workers)), 1.5, "workers outlived consent")
        assert not list(root.rglob("*.vsc"))
        print(f"cancel: both workers exited {(time.monotonic()-start)*1000:.0f} ms after disable", flush=True)
    for mode in ("staged", "lost"):
        with run_fixture(folder, mode, .1) as (root, state):
            wait_until(lambda: state["receipt"], 10, "missing activation request")
            assert state["receipt"]["outcome"] == "active", state["receipt"]
            if mode == "staged":
                wait_until(lambda: not list(root.rglob("*.vsc")), 2.5, "uncommitted sample survived revoke")
            else:
                wait_until(lambda: state["checked"], 4, "lost response not reconciled")
                assert len(list(root.rglob("*.vsc"))) == 1, "activated ciphertext was erased"
            print(mode, "receipt reconciliation PASS", flush=True)
    if long:
        with run_fixture(folder, "slow", 50, 55) as (root, state):
            wait_until(lambda: state["receipt"] and state["complete"], 65, "slow tasks failed to finish")
            heartbeats = state["heartbeats"]
            gap = max(b-a for a, b in zip(heartbeats, heartbeats[1:]))
            assert len(heartbeats) > 34 and gap < 1.5 and state["complete"]["ok"]
            assert state["receipt"]["outcome"] == "active"
            print(f"50s enrollment + 55s analysis: {len(heartbeats)} renewals, max gap {gap:.3f}s", flush=True)


def check_live(folder):
    root = folder / "live"
    root.mkdir()
    seed_isolated_speaker_models(root)
    with LoopbackThreadingHTTPServer(("127.0.0.1", 0), Fixture) as service:
        state = service.state = dict(root=root, calls=[], http_ok=False, config_started=False, closed=[], identity=[])
        threading.Thread(target=service.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        env = dict(os.environ, FIXTURE_DIR=str(root), VERA_WORKBENCH_STATE_DIR=str(root),
                   SECRET_API_KEY_LEAK_PROBE="synthetic-secret-must-not-leak")
        env.pop("VERA_SPEAKER_MODELS_DIR", None)
        process = subprocess.Popen([folder / "Smoke", root, str(service.server_port), "--live"],
                                   env=env, start_new_session=True)
        try:
            assert process.wait(timeout=20) == 0
            assert state["config_started"] and state["http_ok"], state
            commands = [json.loads(line) for line in (root / "commands").read_text().splitlines()]
            assert len(set(c["request_id"] for c in commands)) == len(commands)
            assert [c["revision"] for c in commands if c["segment_id"] == "aba"] == [1, 2, 3]
            assert sorted((d["segment_id"], d["revision"]) for d in state["calls"]) == [
                ("aba", 3), ("delayed", 1), ("rejected", 1)], state
            control = [json.loads(line) for line in (root / "control_commands").read_text().splitlines()] if (root / "control_commands").exists() else []
            assert any(c.get("cmd") == "update_anchored_groups" and c.get("groups") == ["g9"] for c in control), control
            assert set(state["closed"]) >= {"ls_1_0123456789ab", "ls_2_0123456789ab", "ls_5_0123456789ab"}, state
            print("Reordered, malformed, duplicate, missing and old requests, ABA and HTTP drain PASS", flush=True)
        finally:
            service.shutdown()
            try:
                os.killpg(process.pid, 15)
            except ProcessLookupError:
                pass
            process.wait(timeout=4)


def check_poll_resilience(folder):
    root = folder / "poll_resilience"
    root.mkdir()
    seed_isolated_speaker_models(root)
    with LoopbackThreadingHTTPServer(("127.0.0.1", 0), Fixture) as service:
        state = service.state = dict(
            root=root, calls=[], closed=[], identity=[], polls=[], heartbeats=[],
            disabled=False, receipt=None, claimed=False, offline=False,
            mode="poll_resilience", poll_count=0, phase="transient",
        )
        threading.Thread(target=service.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        env = dict(os.environ, FIXTURE_DIR=str(root), VERA_WORKBENCH_STATE_DIR=str(root),
                   SECRET_API_KEY_LEAK_PROBE="synthetic-secret-must-not-leak")
        env.pop("VERA_SPEAKER_MODELS_DIR", None)
        # Also exercise a pre-wake backend. Other smoke cases use the paired 60 s cap.
        process = subprocess.Popen([folder / "Smoke", root, str(service.server_port),
                                    "--poll-resilience", "--legacy-backend"],
                                   env=env, start_new_session=True)
        revoked_file = root / "revoked.jsonl"

        def read_revoked():
            if not revoked_file.exists():
                return []
            return [json.loads(line) for line in revoked_file.read_text().splitlines() if line.strip()]

        try:
            # Wait through poll #0 (200), #1 (503), #2 (503), #3 (200 recovery).
            wait_until(lambda: state["poll_count"] >= 4, 8, "did not reach 4th poll")
            assert not state["closed"], f"Session must survive 2 transient 503 polls: {state['closed']}"
            assert read_revoked() == [], f"Unexpected early revoke after 2 transient 503 polls: {read_revoked()}"

            # Polls #4, #5, #6 return 3 consecutive 503s -> must fail closed with unexpected=True.
            wait_until(lambda: len(read_revoked()) >= 1 and "ls_9_0123456789ab" in state["closed"],
                       8, f"Did not fail closed after 3 consecutive 503 polls: polls={state['poll_count']} closed={state['closed']} revoked={read_revoked()}")
            first_ev = read_revoked()[0]
            assert first_ev["session_id"] == "ls_9_0123456789ab" and first_ev["unexpected"] is True, first_ev

            # Normal consent disable (200 OK feature_enabled=false) must fail closed with unexpected=False.
            state["phase"] = "normal_disable"
            (root / "adopt_second").touch()
            wait_until(lambda: len(read_revoked()) >= 2 and "ls_10_0123456789ab" in state["closed"],
                       8, f"Did not close on normal feature disable: closed={state['closed']} revoked={read_revoked()}")
            second_ev = read_revoked()[1]
            assert second_ev["session_id"] == "ls_10_0123456789ab" and second_ev["unexpected"] is False, second_ev

            # Explicit 401 and 403 rejections must revoke on the VERY FIRST tick (not tolerated for 3 ticks).
            state["phase"] = "auth_401"
            (root / "adopt_third").touch()
            wait_until(lambda: len(read_revoked()) >= 3 and "ls_11_0123456789ab" in state["closed"],
                       5, f"Did not immediately revoke on 401: closed={state['closed']} revoked={read_revoked()}")
            third_ev = read_revoked()[2]
            assert third_ev["session_id"] == "ls_11_0123456789ab" and third_ev["unexpected"] is False, third_ev
            assert state.get("auth_401_polls", 0) == 1, f"401 should stop after 1 poll, saw {state.get('auth_401_polls')}"

            state["phase"] = "auth_403"
            (root / "adopt_fourth").touch()
            wait_until(lambda: len(read_revoked()) >= 4 and "ls_12_0123456789ab" in state["closed"],
                       5, f"Did not immediately revoke on 403: closed={state['closed']} revoked={read_revoked()}")
            fourth_ev = read_revoked()[3]
            assert fourth_ev["session_id"] == "ls_12_0123456789ab" and fourth_ev["unexpected"] is False, fourth_ev
            assert state.get("auth_403_polls", 0) == 1, f"403 should stop after 1 poll, saw {state.get('auth_403_polls')}"

            print("Poll resilience (2x503 survival, 3x503 unexpected revoke, normal disable, immediate 401/403 revoke) PASS", flush=True)
        finally:
            (root / "finish").touch()
            try:
                assert process.wait(timeout=5) == 0
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, 15)
                process.wait(timeout=4)
                raise
            finally:
                service.shutdown()
                try:
                    os.killpg(process.pid, 15)
                except ProcessLookupError:
                    pass


def check_mask_retry_and_flush(folder):
    root = folder / "mask_flush"
    root.mkdir()
    seed_isolated_speaker_models(root)
    with LoopbackThreadingHTTPServer(("127.0.0.1", 0), Fixture) as service:
        state = service.state = dict(root=root, calls=[], http_ok=False, config_started=False, closed=[], identity=[])
        threading.Thread(target=service.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        env = dict(os.environ, FIXTURE_DIR=str(root), VERA_WORKBENCH_STATE_DIR=str(root),
                   SECRET_API_KEY_LEAK_PROBE="synthetic-secret-must-not-leak")
        env.pop("VERA_SPEAKER_MODELS_DIR", None)
        process = subprocess.Popen([folder / "Smoke", root, str(service.server_port), "--mask-flush"],
                                   env=env, start_new_session=True)
        try:
            assert process.wait(timeout=20) == 0
            commands = [json.loads(line) for line in (root / "commands").read_text().splitlines()]
            control = [json.loads(line) for line in (root / "control_commands").read_text().splitlines()] if (root / "control_commands").exists() else []
            flushes = [c for c in control if c.get("cmd") == "flush"]
            assert len(flushes) == 2, f"Expected exactly 2 flushes (1 per active track on normal stop, 0 on revoke), got {control}"

            deferred_cmds = [c for c in commands if c["segment_id"] == "seg_deferred"]
            sys_far_cmds = [c for c in commands if c["segment_id"] == "seg_sys_far"]
            assert len(deferred_cmds) == 5, f"Expected 4 pre-flush + 1 post-flush attempts for seg_deferred, got {len(deferred_cmds)}"
            assert len(sys_far_cmds) == 5, f"Expected 4 pre-flush + 1 post-flush attempts for seg_sys_far, got {len(sys_far_cmds)}"
            gaps = [b["ts"] - a["ts"] for a, b in zip(deferred_cmds[:4], deferred_cmds[1:4])]
            assert gaps[0] >= 0.45 and gaps[1] >= 0.95 and gaps[2] >= 1.95, f"Expected [600, 1200, 2400]ms backoff gaps, got {gaps}"

            sleeping_cmds = [c for c in commands if c["segment_id"] == "seg_sleeping"]
            inflight_cmds = [c for c in commands if c["segment_id"] == "seg_inflight"]
            revoked_cmds = [c for c in commands if c["segment_id"] == "seg_revoked"]
            assert len(sleeping_cmds) == 2, f"Expected 1 pre-flush + 1 post-flush for seg_sleeping, got {len(sleeping_cmds)}"
            assert len(inflight_cmds) == 2, f"Expected 1 pre-flush + 1 post-flush for seg_inflight, got {len(inflight_cmds)}"
            assert len(revoked_cmds) == 1, f"Expected 0 post-revoke retries for seg_revoked, got {len(revoked_cmds)}"

            speech_delivered = {d["segment_id"] for d in state["calls"] if d.get("quality") == "speech"}
            assert speech_delivered == {"seg_deferred", "seg_sys_far", "seg_sleeping", "seg_inflight"}, state["calls"]
            assert not any(d["segment_id"] == "seg_revoked" for d in state["calls"]), state["calls"]
            print("Mask-incomplete [600,1200,2400]ms retry, post-flush latestRequests hit & revoke zero-flush PASS", flush=True)
        finally:
            service.shutdown()
            try:
                os.killpg(process.pid, 15)
            except ProcessLookupError:
                pass
            process.wait(timeout=4)


def check_idle_backoff(folder):
    """Verify disabled-idle AND enabled-idle backoff (no 800ms lock), 503 fast reset, active fast cadence, and 0ms wake()."""
    with run_fixture(folder, "idle_backoff", cut_seconds=1.5, analyze_seconds=0, disabled=True) as (root, state):
        wait_until(lambda: len(state["polls"]) >= 1, 5, "coordinator never performed initial idle poll")
        # 1. Disabled-idle exponential backoff (800 -> 1600 -> 3200 -> ... -> 60000ms): at most 3 polls in 4.2s.
        start_polls = len(state["polls"])
        time.sleep(4.2)
        delta_disabled = len(state["polls"]) - start_polls
        assert 1 <= delta_disabled <= 3, f"expected disabled idle backoff (1..3 polls in 4.2s), got {delta_disabled}"

        # 2. Transient 503 resets backoff immediately so error recovery is not delayed.
        state["fail_next_poll"] = True
        before_failure = len(state["polls"])
        wait_until(lambda: len(state["polls"]) >= before_failure + 2, 6.0,
                   "idle poll did not retry after transient error")
        retry_gap = state["polls"][before_failure + 1] - state["polls"][before_failure]
        assert retry_gap < 1.4, f"idle backoff persisted after a 503: {retry_gap:.2f}s"

        # 3. Re-enabling WITH queued work (enrollment taking 1.5s) resumes fast ~800ms polling.
        state["disabled"] = False
        before_active = len(state["polls"])
        wait_until(lambda: state["receipt"] is not None, 8.0, "queued enrollment never completed")
        # At least one active-cadence gap (< 1.4s) occurred while work was active.
        active_gaps = [b - a for a, b in zip(state["polls"][before_active:], state["polls"][before_active + 1:])]
        assert any(g < 1.4 for g in active_gaps), f"expected fast ~800ms cadence while work active, gaps={active_gaps}"

        # 4. Enabled-idle (feature_enabled=True, queue now empty!) MUST ALSO back off exponentially (fixing 800ms lock)!
        # Allow post-enrollment wake poll to settle, then observe 5.2s of enabled-idle time:
        # fixed 800ms would fire >= 6 polls; exponential backoff (800 -> 1600 -> 3200 -> 6400) fires <= 3 polls!
        time.sleep(0.3)
        idle_enabled_start = len(state["polls"])
        time.sleep(5.2)
        delta_enabled_idle = len(state["polls"]) - idle_enabled_start
        assert 1 <= delta_enabled_idle <= 3, f"enabled+idle remained stuck at fast polling ({delta_enabled_idle} polls in 5.2s)"

        # 5. Calling wake() while backed off interrupts the long idle sleep immediately (< 350ms)
        #    and resets pollIntervalMS back to active cadence (next idle poll ~1.6s, not 6.4s/10s).
        before_wake = len(state["polls"])
        wake_t0 = time.monotonic()
        (root / "wake").touch()
        wait_until(lambda: len(state["polls"]) >= before_wake + 1, 1.0, "wake() did not interrupt idle backoff")
        wake_latency_ms = (time.monotonic() - wake_t0) * 1000.0
        assert wake_latency_ms < 400.0, f"wake() latency too high: {wake_latency_ms:.1f}ms"
        wait_until(lambda: len(state["polls"]) >= before_wake + 2, 2.6,
                   "wake() did not reset enabled-idle backoff interval to 800->1600ms")
        post_wake_gap = state["polls"][before_wake + 1] - state["polls"][before_wake]
        assert post_wake_gap < 2.4, f"post-wake interval remained backed off: {post_wake_gap:.2f}s"
        print(f"Idle backoff PASS (disabled={delta_disabled}/4.2s [cap 60s], enabled-idle={delta_enabled_idle}/5.2s [cap 10s], wake={wake_latency_ms:.0f}ms, post-wake={post_wake_gap:.2f}s)", flush=True)


def check_group_queries_and_proxy_bypass(folder):
    """Verify omit_segment_embeddings + group_queries matching + rejection preservation + proxy bypass + legacy fallback."""
    proxy_env = {
        "http_proxy": "http://127.0.0.1:1",
        "HTTP_PROXY": "http://127.0.0.1:1",
        "https_proxy": "http://127.0.0.1:1",
        "HTTPS_PROXY": "http://127.0.0.1:1",
    }
    for mode_label in ("group_queries", "legacy_embeddings"):
        env = dict(proxy_env, GROUP_QUERY_MODE=mode_label)
        with run_fixture(folder, f"ipc_{mode_label}", cut_seconds=0.05, analyze_seconds=0.05,
                         disabled=False, extra_env=env, group_query_test=True) as (root, state):
            wait_until(lambda: state["receipt"] is not None and state["complete"] is not None, 10.0,
                       f"{mode_label} failed under proxy env")
            analyze_req = json.loads((root / "analyze_file_req.json").read_text())
            assert analyze_req.get("omit_segment_embeddings") is True, analyze_req
            suggestions = state["complete"]["group_suggestions"]
            # g1 (segment s1) matches enrolled PROFILE; g2 (segment s2) is rejected via rejected_by_segment!
            assert suggestions.get("g1", {}).get("profile_id") == PROFILE, suggestions
            assert "g2" not in suggestions, f"rejected_by_segment violated for g2: {suggestions}"
    print("Group queries IPC + rejected_by_segment + legacy fallback + loopback proxy bypass PASS", flush=True)


def check_r4_stale_idle(folder):
    root = folder / "stale_idle"
    root.mkdir()
    subprocess.run([folder / "Smoke", root, "1", "--r4-stale-idle"], check=True, timeout=5,
                   env=dict(os.environ, VERA_WORKBENCH_STATE_DIR=str(root)))
    print("R4 cancelled idle callback leaves replacement intact PASS", flush=True)


def check_r4_stale_queue(folder):
    with run_fixture(folder, "stale_queue", extra_env={"UTILITY_MODE": "1"}) as (root, state):
        wait_until((root / "poll-1").exists, 4, "first queue snapshot missing")
        state["disabled"] = True
        (root / "wake").touch()
        wait_until((root / "wake-ack").exists, 2, "coordinator failed to notice queue change")
        (root / "release-1").touch()
        wait_until((root / "poll-2").exists, 2, "stale queue was not refreshed")
        time.sleep(.35)
        assert not (root / "utility_requests.log").exists() and not (root / "embed_cut").exists(), (
            "Superseded queue started inference after disable wake")
        (root / "release-2").touch()
        print("R4 stale pending snapshot skipped after wake PASS", flush=True)


def check_r4_sample_withdrawal(folder):
    with run_fixture(folder, "withdrawal", extra_env={"UTILITY_MODE": "1"}) as (root, state):
        marker = root / "utility_pids.log"
        wait_until(lambda: (root / "utility_requests.log").exists() and running(marker), 4, "no utility request")
        state.update(health_release=threading.Event(), withdrawn=True)
        (root / "wake").touch()
        wait_until(lambda: state.get("vault_health"), 3, "vault health check missing")
        wait_until(lambda: not running(marker), 1.5, "withdrawn enrollment waited for unrelated vault report")
        assert not state["receipt"] and not list(root.rglob("*.vsc")) and not (root / "embed_cut").exists()
        state["health_release"].set()
        print("R4 sample withdrawn before slow vault report PASS", flush=True)


def check_r4_disable_requeue(folder):
    with run_fixture(folder, "r4_requeue", cut_seconds=.6, extra_env={
        "UTILITY_MODE": "1", "VERA_SPEAKER_UTILITY_IDLE_SECONDS": "60",
    }) as (root, state):
        marker = root / "utility_pids.log"
        requests = root / "utility_requests.log"
        wait_until(lambda: requests.exists() and running(marker), 4, "utility worker did not start")
        state["disabled"] = True
        (root / "wake").touch()
        wait_until(lambda: not running(marker), 1.5, "disabled utility request still running")
        assert not state["receipt"] and not list(root.rglob("*.vsc"))
        state["disabled"] = False
        (root / "wake").touch()
        wait_until(lambda: state["receipt"], 4, "newly authorized sample did not resume")
        reqs = [json.loads(line) for line in requests.read_text().splitlines()]
        assert len(reqs) == 2 and reqs[0]["pid"] != reqs[1]["pid"], reqs
        assert state["receipt"]["outcome"] == "active" and len(list(root.rglob("*.vsc"))) == 1
        assert not (root / "embed_cut").exists(), "cancellation fell back to a one-shot worker"
        idle = root / "idle_pid"
        idle.write_text(str(reqs[1]["pid"]))
        assert running(idle)
        state["disabled"] = True
        (root / "wake").touch()
        wait_until(lambda: not running(idle), 1.5, "disabled warm worker outlived consent")
        print("R4 disable active request, re-enqueue and stop warm worker PASS", flush=True)


def check_r4_parallel_attach_and_utility_worker(folder):
    """Verify R4 parallel dual-track attachLiveSession + mid-flight cancel zero-orphan,
    plus persistent utility worker reuse, SIGKILL crash transparent recovery, and idle auto-reap."""
    # 1. Parallel attachLiveSession + mid-flight cancel zero-orphan
    root_par = folder / "r4_parallel"
    root_par.mkdir()
    seed_isolated_speaker_models(root_par)
    with LoopbackThreadingHTTPServer(("127.0.0.1", 0), Fixture) as service:
        service.state = dict(root=root_par, mode="parallel_attach", calls=[], http_ok=False, config_started=False, closed=[], identity=[])
        threading.Thread(target=service.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        env = dict(os.environ, FIXTURE_DIR=str(root_par), VERA_WORKBENCH_STATE_DIR=str(root_par),
                   LIVE_READY_DELAY="0.35", SECRET_API_KEY_LEAK_PROBE="synthetic-secret-must-not-leak")
        env.pop("VERA_SPEAKER_MODELS_DIR", None)
        proc = subprocess.Popen([folder / "Smoke", root_par, str(service.server_port), "--r4-parallel-attach"],
                                env=env, start_new_session=True)
        try:
            assert proc.wait(timeout=15) == 0
            assert sorted(service.state["closed"]) == ["ls_41_0123456789ab", "ls_42_0123456789ab"]
            pids = [int(x) for x in (root_par / "live_pids.log").read_text().splitlines() if x.strip()]
            assert len(pids) == 4, f"Expected 4 spawned live worker PIDs (2 parallel + 2 cancelled), got {pids}"
            def all_dead():
                for pid in pids:
                    try:
                        os.kill(pid, 0)
                        return False
                    except ProcessLookupError:
                        continue
                return True
            wait_until(all_dead, 2.0, f"Orphan live workers survived cancel/stop: {pids}")
            print(f"R4 parallel attachLiveSession + cancel zero-orphan PASS (4 PIDs cleanly terminated)", flush=True)
        finally:
            service.shutdown()
            try:
                os.killpg(proc.pid, 15)
            except ProcessLookupError:
                pass
            proc.wait(timeout=4)

    # 2. Persistent utility worker reuse, crash recovery on req #3, and 1.2s idle auto-reap
    root_util = folder / "r4_utility"
    root_util.mkdir()
    seed_isolated_speaker_models(root_util)
    audio = root_util / "sample.caf"
    audio.write_bytes(b"isolated fixture")
    st = audio.stat()
    identity = [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]
    enroll_queue = [
        dict(sample_id="1" * 32, profile_id=PROFILE, sample_version=1, start_ms=0, end_ms=3200,
             audio_path="sample.caf", audio_identity=identity),
        dict(sample_id="2" * 32, profile_id=PROFILE, sample_version=1, start_ms=0, end_ms=3200,
             audio_path="sample.caf", audio_identity=identity),
        dict(sample_id="3" * 32, profile_id=PROFILE, sample_version=1, start_ms=0, end_ms=3200,
             audio_path="sample.caf", audio_identity=identity),
    ]
    with LoopbackThreadingHTTPServer(("127.0.0.1", 0), Fixture) as service:
        state = service.state = dict(
            polls=[], heartbeats=[], receipt=None, receipts=[], enroll_queue=enroll_queue,
            claimed=False, disabled=False, checked=False, mode="utility", complete=None,
            identity=identity, offline=False,
        )
        threading.Thread(target=service.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        env = dict(os.environ, FIXTURE_DIR=str(root_util), VERA_WORKBENCH_STATE_DIR=str(root_util),
                   UTILITY_MODE="1", UTILITY_CRASH_ON_REQ="3", DELAY_embed_cut="0.02",
                   VERA_SPEAKER_UTILITY_IDLE_SECONDS="1.2",
                   SECRET_API_KEY_LEAK_PROBE="synthetic-secret-must-not-leak")
        env.pop("VERA_SPEAKER_MODELS_DIR", None)
        proc = subprocess.Popen([folder / "Smoke", root_util, str(service.server_port)],
                                env=env, start_new_session=True)
        try:
            wait_until(lambda: len(state["receipts"]) == 3, 12.0,
                       f"Expected 3 active receipts via utility worker (including crash recovery), got {state['receipts']}")
            assert all(r["outcome"] == "active" for r in state["receipts"]), state["receipts"]
            reqs = [json.loads(line) for line in (root_util / "utility_requests.log").read_text().splitlines() if line.strip()]
            # Req 1 and Req 2 MUST share the exact same warm PID; Req 3 crashed and respawned transparently on a new PID!
            assert len(reqs) == 4, f"Expected 4 utility attempts (2 warm + 1 crash + 1 transparent retry), got {reqs}"
            assert reqs[0]["pid"] == reqs[1]["pid"] == reqs[2]["pid"], f"Expected same warm utility PID for first 3 calls: {reqs}"
            assert reqs[3]["pid"] != reqs[0]["pid"], f"Expected respawned utility PID after SIGKILL crash: {reqs}"
            respawned_pid = reqs[3]["pid"]
            # Wait for 1.2s idle auto-reap -> respawned utility worker must exit on its own!
            def pid_dead(pid):
                try:
                    os.kill(pid, 0)
                    return False
                except ProcessLookupError:
                    return True
            wait_until(lambda: pid_dead(respawned_pid), 4.0, f"Idle utility worker PID {respawned_pid} did not auto-reap!")
            print(f"R4 persistent utility worker PASS (2 warm hits on PID {reqs[0]['pid']}, transparent SIGKILL recovery -> PID {respawned_pid}, 1.2s idle auto-reap)", flush=True)
        finally:
            (root_util / "finish").touch()
            try:
                assert proc.wait(timeout=5) == 0
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, 15)
                proc.wait(timeout=4)
                raise
            finally:
                service.shutdown()
                try:
                    os.killpg(proc.pid, 15)
                except ProcessLookupError:
                    pass


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="vera-coordinator-") as tmp:
        folder = Path(tmp)
        compile_fixture(folder)
        if "--live-only" not in sys.argv:
            check_control(folder, "--long" in sys.argv)
        check_live(folder)
        check_mask_retry_and_flush(folder)
        check_poll_resilience(folder)
        check_idle_backoff(folder)
        check_r4_stale_idle(folder)
        check_r4_stale_queue(folder)
        check_r4_sample_withdrawal(folder)
        check_r4_disable_requeue(folder)
        check_r4_parallel_attach_and_utility_worker(folder)
        check_group_queries_and_proxy_bypass(folder)
