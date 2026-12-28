#!/usr/bin/env python3
"""Exercise 50WH R5 parallel offline SpeakerLocalCoordinator orchestration:
1. VECLIB_MAXIMUM_THREADS=1 + OMP_NUM_THREADS=1 worker environment contract
2. 2-track and 6-track parallel runOfflineAnalysis (bounded concurrency <= 4),
   inverted completion timing proving 100% byte-exact index-ordered group IDs & output parity
3. Mid-flight track failure -> immediate sibling SpeakerWorker termination (0 orphans) + error preserved
4. Mid-flight disable/revocation -> ALL concurrent SpeakerWorkers terminated (0 orphans) + no failed overwrite
"""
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


NATIVE = Path(__file__).resolve().parents[1]
PROFILE = "b" * 32


class LoopbackThreadingHTTPServer(ThreadingHTTPServer):
    request_queue_size = 128

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name = "127.0.0.1"
        self.server_port = self.server_address[1]


MOCK_WORKER = r"""
import json, os, signal, sys, time
from pathlib import Path

if sys.argv[1:] == ["--fixture-preflight"]:
    sys.exit(0)

assert os.environ.get("VECLIB_MAXIMUM_THREADS") == "1", f"missing VECLIB_MAXIMUM_THREADS=1: {os.environ.get('VECLIB_MAXIMUM_THREADS')}"
assert os.environ.get("OMP_NUM_THREADS") == "1", f"missing OMP_NUM_THREADS=1: {os.environ.get('OMP_NUM_THREADS')}"
assert "SECRET_API_KEY_LEAK_PROBE" not in os.environ, "host secret leaked"

root = Path(os.environ["FIXTURE_DIR"])
req = json.load(sys.stdin)
assert req["mode"] == "analyze_file"
audio_name = Path(req["audio_path"]).name
pid = os.getpid()

# Record active concurrency atomically via marker file
active_file = root / f"active_{pid}_{audio_name}"
active_file.write_text(str(pid))
with (root / "worker_events.jsonl").open("a") as f:
    f.write(json.dumps({"event": "start", "pid": pid, "audio": audio_name, "ts": time.monotonic()}) + "\n")

def cleanup(*_):
    active_file.unlink(missing_ok=True)
    sys.exit(0)

signal.signal(signal.SIGTERM, signal.SIG_IGN if audio_name == "stalled_cleanup.caf" else cleanup)

try:
    delays = json.loads(os.environ.get("TRACK_DELAYS_JSON", "{}"))
    fail_tracks = set(json.loads(os.environ.get("FAIL_TRACKS_JSON", "[]")))
    delay = float(delays.get(audio_name, 0.05))
    time.sleep(delay)
    if audio_name in fail_tracks:
        print(json.dumps({"ok": False, "error": "audio_load_failed"}), flush=True)
        sys.exit(69)
    segs = req["segments"]
    out_segs = []
    group_queries = {}
    for idx, seg in enumerate(segs):
        gid = f"g{(idx % 2) + 1}"
        out_segs.append({
            "segment_id": seg["segment_id"],
            "quality": "speech",
            "group": gid,
            "voiced_ms": 3100,
            "enroll_eligible": True,
        })
        vec = [0.0] * 256
        vec[(hash(audio_name + gid) % 16)] = 1.0
        group_queries[gid] = vec
    print(json.dumps({"ok": True, "segments": out_segs, "group_queries": group_queries}), flush=True)
finally:
    active_file.unlink(missing_ok=True)
    with (root / "worker_events.jsonl").open("a") as f:
        f.write(json.dumps({"event": "end", "pid": pid, "audio": audio_name, "ts": time.monotonic()}) + "\n")
"""

HARNESS_SWIFT = r"""
@main
private struct R5ParallelCoordinatorSmoke {
    static func main() async throws {
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        let port = Int(CommandLine.arguments[2])!
        let coordinator = SpeakerLocalCoordinator(
            vaultRoot: root.appendingPathComponent("vault", isDirectory: true),
            outputRoot: root, port: port, agentToken: "fixture", localSpeakerToken: "fixture",
            useLoginKeychainUnlock: false,
            supportsBackendWake: true,
            extraWorkerEnvironmentKeys: [
                "FIXTURE_DIR", "TRACK_DELAYS_JSON", "FAIL_TRACKS_JSON",
                "VERA_SPEAKER_COREML_CACHE_DIR", "VERA_SPEAKER_MODELS_DIR",
            ],
            onMeetingUpdated: { _ in }
        )
        signal(SIGPIPE, SIG_IGN)
        await coordinator.verifyR5WorkerEnvAndConcurrencyCap()
        let loop = Task { await coordinator.serve() }
        let wakeFlag = root.appendingPathComponent("wake")
        while !FileManager.default.fileExists(atPath: root.appendingPathComponent("finish").path) {
            if FileManager.default.fileExists(atPath: wakeFlag.path) {
                try? FileManager.default.removeItem(at: wakeFlag)
                await coordinator.wake()
            }
            try await Task.sleep(for: .milliseconds(25))
        }
        loop.cancel()
        await coordinator.shutdown()
        await loop.value
    }
}

private extension SpeakerLocalCoordinator {
    func verifyR5WorkerEnvAndConcurrencyCap() {
        precondition(Self.maxOfflineTrackConcurrency == 4,
                     "Expected maxOfflineTrackConcurrency == 4, got \(Self.maxOfflineTrackConcurrency)")
        let env = Self.makeWorkerEnvironment(extraKeys: [], hostEnvironment: [
            "SECRET_API_KEY_LEAK_PROBE": "must-strip",
            "VERA_SPEAKER_COREML_CACHE_DIR": "/tmp/cache",
        ])
        precondition(env["VECLIB_MAXIMUM_THREADS"] == "1", "VECLIB_MAXIMUM_THREADS must default to 1")
        precondition(env["OMP_NUM_THREADS"] == "1", "OMP_NUM_THREADS must default to 1")
        precondition(env["SECRET_API_KEY_LEAK_PROBE"] == nil, "Secret env var leaked")
    }
}
"""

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


def seed_isolated_models(root: Path):
    model_dir = root / "Models" / "SpeakerModels-v1"
    model_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(model_dir, 0o700)
    for rel, size in SPEAKER_MODEL_FILES.items():
        p = model_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(p.parent, 0o700)
        fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            os.ftruncate(fd, size)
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
    rp = model_dir / "manifest-receipt.json"
    rp.write_text(json.dumps(receipt), encoding="utf-8")
    os.chmod(rp, 0o600)


def make_audio_file(root: Path, name: str):
    p = root / name
    p.write_bytes(f"synthetic-{name}".encode())
    st = p.stat()
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]


def wait_until(pred, limit: float, msg: str):
    deadline = time.monotonic() + limit
    while not pred():
        if time.monotonic() >= deadline:
            raise AssertionError(msg)
        time.sleep(0.02)


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def compile_harness(folder: Path, worker_binary: Path | None = None):
    source = NATIVE / "Sources" / "DesktopHost"
    worker_dst = folder / "SpeakerWorker"
    if worker_dst.exists() or worker_dst.is_symlink():
        worker_dst.unlink()
    if worker_binary is None:
        worker_dst.write_text("#!" + sys.executable + "\n" + MOCK_WORKER)
        worker_dst.chmod(0o700)
        # Measure script startup on a separate file so check_cold_start still
        # exercises the first invocation of the coordinator's worker.
        probe = folder / "FixturePreflight"
        probe.write_bytes(worker_dst.read_bytes())
        probe.chmod(0o700)
        started = time.monotonic()
        subprocess.run([str(probe), "--fixture-preflight"], env={}, check=True, timeout=10)
        print(f"Mock worker first launch: {(time.monotonic() - started) * 1000:.1f}ms", flush=True)
    else:
        os.symlink(worker_binary, worker_dst)
    swift_src = folder / "R5Coordinator.swift"
    swift_src.write_text((source / "SpeakerLocalCoordinator.swift").read_text() + "\n" + HARNESS_SWIFT)
    build_env = os.environ.copy()
    if build_env.get("VERA_NO_SMOKE_CACHE") == "1":
        build_env.update(VERA_NO_SMOKE_CACHE="0", VERA_SMOKE_CACHE_DIR=str(folder / "build"))
    cached = subprocess.check_output([
        "/bin/zsh", "-c",
        'set -euo pipefail; source "$1/scripts/_smoke_cache.sh"; '
        'vera_ensure_audiocore "$1"; vera_ensure_speaker_vault_obj "$1"; vera_ensure_speaker_matcher_obj "$1" ""; '
        'vera_build_cached_bin "NativePerfR5CoordinatorSmoke" 1 "" "" '
        '--objs "$VERA_SPEAKER_VAULT_OBJ" "$VERA_SPEAKER_MATCHER_OBJ" '
        '--compile "$2" '
        '--peers "$1/Sources/DesktopHost/SpeakerVault.swift" "$1/Sources/DesktopHost/SpeakerMatcher.swift"; '
        'print -r -- "$VERA_CACHED_BIN"',
        "_", str(NATIVE), str(swift_src),
    ], env=build_env, text=True).strip().splitlines()[-1]
    smoke_link = folder / "Smoke"
    if smoke_link.exists() or smoke_link.is_symlink():
        smoke_link.unlink()
    os.symlink(cached, smoke_link)


class MockBackend(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        state = self.server.state
        url = urlparse(self.path)
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if url.path.endswith("/pending"):
            active = not state["disabled"]
            can_analyze = active and not state["claimed"]
            reply = {
                "feature_enabled": active,
                "project_id": "project",
                "owner_id": "owner",
                "enrollments": [],
                "active_analysis_job_id": "offline" if active and state["claimed"] else None,
                "active_claim_token": "lease" if active and state["claimed"] else None,
                "analyses": [{"job_id": "offline", "meeting_id": "m"}] if can_analyze else [],
                "removals": [],
            }
        elif url.path.endswith("/claim"):
            state["claimed"] = True
            state["claim_ts"] = time.monotonic()
            reply = {
                "claim_token": "lease",
                "match_enabled": False,
                "tracks": state["tracks"],
            }
        elif url.path.endswith("/complete"):
            state["complete"] = body
            state["complete_ts"] = time.monotonic()
            reply = {"ok": True}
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


def run_case(folder: Path, name: str, tracks, extra_env=None, wait_complete=True, on_started=None):
    root = folder / name
    root.mkdir()
    seed_isolated_models(root)
    for t in tracks:
        if "audio_identity" not in t:
            t["audio_identity"] = make_audio_file(root, t["audio_path"])
    with LoopbackThreadingHTTPServer(("127.0.0.1", 0), MockBackend) as srv:
        state = srv.state = {"disabled": False, "claimed": False, "tracks": tracks, "complete": None}
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        env = dict(
            os.environ,
            FIXTURE_DIR=str(root),
            VERA_WORKBENCH_STATE_DIR=str(root),
            SECRET_API_KEY_LEAK_PROBE="must-not-leak",
        )
        env.pop("VERA_SPEAKER_MODELS_DIR", None)
        if extra_env:
            env.update(extra_env)
        proc = subprocess.Popen([str(folder / "Smoke"), str(root), str(srv.server_port)], env=env, start_new_session=True)
        try:
            if on_started:
                on_started(root, state)
            if wait_complete:
                wait_until(lambda: state["complete"] is not None, 15.0, f"{name}: did not receive /complete")
            return root, state
        finally:
            (root / "finish").touch()
            try:
                assert proc.wait(timeout=6) == 0, f"{name}: smoke exited {proc.returncode}"
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, 15)
                proc.wait(timeout=4)
                raise
            finally:
                srv.shutdown()
                try:
                    os.killpg(proc.pid, 15)
                except ProcessLookupError:
                    pass


def dual_track_timing(root, state):
    # The two delays add up to less than the wall-time limit. Check the worker
    # lifetimes directly so even a fast serial execution cannot pass.
    events = [json.loads(line) for line in (root / "worker_events.jsonl").read_text().splitlines() if line.strip()]
    by_key = {(ev["audio"], ev["event"]): ev for ev in events}
    expected = {(name, action) for name in ("mic.caf", "sys.caf") for action in ("start", "end")}
    assert len(events) == 4 and by_key.keys() == expected, f"Incomplete or duplicate worker events: {events}"

    def interval(name):
        start, end = by_key[name, "start"], by_key[name, "end"]
        assert start["pid"] == end["pid"] and start["ts"] < end["ts"], f"Invalid worker interval: {name}"
        return start["ts"], end["ts"]

    mic_start, mic_end = interval("mic.caf")
    sys_start, sys_end = interval("sys.caf")
    assert by_key["mic.caf", "start"]["pid"] != by_key["sys.caf", "start"]["pid"], "Expected two workers"
    overlap = min(mic_end, sys_end) - max(mic_start, sys_start)
    first = min(mic_start, sys_start) - state["claim_ts"]
    finish = state["complete_ts"] - max(mic_end, sys_end)
    timing = (f"first start={first*1000:.1f}ms, overlap={overlap*1000:.1f}ms, "
              f"last end to complete={finish*1000:.1f}ms")
    assert first >= 0 and finish >= 0, f"Worker interval outside the claimed job: {timing}"
    assert overlap > 0, f"Dual-track workers did not overlap: {timing}"
    assert sys_end < mic_end, f"Expected the second track to finish first: {timing}"
    return timing


def check_cold_start(folder: Path):
    # Measure the first invocation of the newly created worker separately.
    # No simulated inference delay: this case measures launch and round trip.
    root, state = run_case(folder, "cold_start", [{
        "audio_path": "cold.caf", "source": "microphone", "epoch": "cold",
        "segments": [{"segment_id": "cold1", "start_ms": 0, "end_ms": 3200}],
    }], extra_env={"TRACK_DELAYS_JSON": json.dumps({"cold.caf": 0.0})})
    assert state["complete"]["ok"] is True, state["complete"]
    segments = state["complete"]["segments"]
    assert [(s["segment_id"], s["source"], s["group"]) for s in segments] == [
        ("cold1", "microphone", "g1")
    ], segments
    events = [json.loads(line) for line in (root / "worker_events.jsonl").read_text().splitlines()]
    assert [(e["audio"], e["event"]) for e in events] == [("cold.caf", "start"), ("cold.caf", "end")], events
    start, end = events
    assert start["pid"] == end["pid"] and state["claim_ts"] <= start["ts"] <= end["ts"] <= state["complete_ts"]
    wall = state["complete_ts"] - state["claim_ts"]
    launch = start["ts"] - state["claim_ts"]
    timing = f"wall={wall*1000:.0f}ms, first start={launch*1000:.1f}ms"
    assert wall < 0.75, f"Cold worker round trip expected < 0.75s: {timing}"
    print(f"Cold worker round trip PASS ({timing})", flush=True)


def main():
    with tempfile.TemporaryDirectory(prefix="vera-r5-coord-") as tmp:
        folder = Path(tmp)
        compile_harness(folder)
        check_cold_start(folder)

        # 1. Inverted completion must still produce input-ordered groups g1..g4.
        tracks_2 = [
            {"audio_path": "mic.caf", "source": "microphone", "epoch": "e1",
             "segments": [{"segment_id": "m1", "start_ms": 0, "end_ms": 3200}, {"segment_id": "m2", "start_ms": 3200, "end_ms": 6400}]},
            {"audio_path": "sys.caf", "source": "system", "epoch": "e1",
             "segments": [{"segment_id": "s1", "start_ms": 0, "end_ms": 3200}, {"segment_id": "s2", "start_ms": 3200, "end_ms": 6400}]},
        ]
        root2, st2 = run_case(folder, "parallel_2_inverted", tracks_2, extra_env={
            "TRACK_DELAYS_JSON": json.dumps({"mic.caf": 0.40, "sys.caf": 0.05}),
        })
        assert st2["complete"]["ok"] is True, st2["complete"]
        wall2 = st2["complete_ts"] - st2["claim_ts"]
        segs2 = st2["complete"]["segments"]
        assert [(s["segment_id"], s["source"], s["group"]) for s in segs2] == [
            ("m1", "microphone", "g1"),
            ("m2", "microphone", "g2"),
            ("s1", "system", "g3"),
            ("s2", "system", "g4"),
        ], f"Inverted-completion track folding order broken: {segs2}"
        timing = dual_track_timing(root2, st2)
        assert wall2 < 0.75, f"2-track parallel took {wall2:.2f}s (expected < 0.75s): {timing}"
        print(f"1. Dual-track inverted-delay parallel PASS (wall={wall2*1000:.0f}ms, {timing}, byte-exact g1..g4 index order)", flush=True)

        # 2. 6-track bounded concurrency (<= 4 simultaneous workers!) + deterministic index order g1..g12
        tracks_6 = [
            {"audio_path": f"t{i}.caf", "source": "microphone" if i % 2 == 0 else "system", "epoch": f"e{i // 2}",
             "segments": [{"segment_id": f"t{i}_a", "start_ms": 0, "end_ms": 3200}, {"segment_id": f"t{i}_b", "start_ms": 3200, "end_ms": 6400}]}
            for i in range(6)
        ]
        root6, st6 = run_case(folder, "parallel_6_capped", tracks_6, extra_env={
            "TRACK_DELAYS_JSON": json.dumps({f"t{i}.caf": 0.25 for i in range(6)}),
        })
        assert st6["complete"]["ok"] is True, st6["complete"]
        events6 = [json.loads(line) for line in (root6 / "worker_events.jsonl").read_text().splitlines() if line.strip()]
        # Compute peak overlapping workers from exact start/end timestamps
        points = []
        for ev in events6:
            points.append((ev["ts"], 1 if ev["event"] == "start" else -1))
        points.sort()
        cur = 0
        peak = 0
        for _, d in points:
            cur += d
            peak = max(peak, cur)
        assert 2 <= peak <= 4, f"Expected peak concurrency in 2..4, got {peak}"
        segs6 = st6["complete"]["segments"]
        expected6 = [(f"t{i}_{ab}", f"g{2*i + (1 if ab == 'a' else 2)}") for i in range(6) for ab in ("a", "b")]
        assert [(s["segment_id"], s["group"]) for s in segs6] == expected6, f"6-track group order mismatch: {segs6}"
        print(f"2. 6-track bounded concurrency PASS (peak_workers={peak} <= 4, byte-exact g1..g12)", flush=True)

        # 3. Harsh condition #4a: Track 0 fails mid-flight -> sibling Track 1 terminated promptly (0 orphans) + error preserved!
        tracks_fail = [
            {"audio_path": "bad.caf", "source": "microphone", "epoch": "e1",
             "segments": [{"segment_id": "b1", "start_ms": 0, "end_ms": 3200}]},
            {"audio_path": "slow_sibling.caf", "source": "system", "epoch": "e1",
             "segments": [{"segment_id": "s1", "start_ms": 0, "end_ms": 3200}]},
            # Simulate a worker blocked while handling the shutdown signal.
            {"audio_path": "stalled_cleanup.caf", "source": "system", "epoch": "e2",
             "segments": [{"segment_id": "s2", "start_ms": 0, "end_ms": 3200}]},
        ]
        root_fail, st_fail = run_case(folder, "midflight_track_fail", tracks_fail, extra_env={
            "TRACK_DELAYS_JSON": json.dumps({"bad.caf": 0.15, "slow_sibling.caf": 15.0, "stalled_cleanup.caf": 3.0}),
            "FAIL_TRACKS_JSON": json.dumps(["bad.caf"]),
        })
        wall_fail = st_fail["complete_ts"] - st_fail["claim_ts"]
        assert st_fail["complete"]["ok"] is False, st_fail["complete"]
        assert "无法读取" in st_fail["complete"]["error"], f"Unexpected error msg: {st_fail['complete']}"
        assert wall_fail < 2.0, f"Sibling was not cancelled promptly on track failure: {wall_fail:.2f}s"
        fail_events = [json.loads(line) for line in (root_fail / "worker_events.jsonl").read_text().splitlines() if line.strip()]
        assert any(e["audio"] == "stalled_cleanup.caf" for e in fail_events), "Stalled sibling did not start"
        pids_fail = {ev["pid"] for ev in fail_events}
        wait_until(lambda: all(not pid_alive(p) for p in pids_fail), 2.0, f"Orphan worker survived failure: {pids_fail}")
        print(f"3. Mid-flight track failure cancels sibling PASS (wall={wall_fail*1000:.0f}ms, 0/{len(pids_fail)} orphans, error preserved)", flush=True)

        # 4. Harsh condition #4b: Mid-flight disable cancels ALL 3 concurrent workers (0 orphans, no ok:false overwrite)
        tracks_cancel = [
            {"audio_path": f"c{i}.caf", "source": "microphone", "epoch": f"e{i}",
             "segments": [{"segment_id": f"c{i}_1", "start_ms": 0, "end_ms": 3200}]}
            for i in range(3)
        ]
        started_pids = []
        def trigger_disable(root: Path, state: dict):
            ev_path = root / "worker_events.jsonl"
            wait_until(lambda: ev_path.exists() and len(ev_path.read_text().splitlines()) >= 3,
                       6.0, "3 concurrent workers did not start")
            for line in ev_path.read_text().splitlines():
                started_pids.append(json.loads(line)["pid"])
            state["disabled"] = True
            (root / "wake").touch()
            wait_until(lambda: all(not pid_alive(p) for p in started_pids),
                       2.5, f"Orphan workers survived disable cancel: {started_pids}")
            time.sleep(0.25)

        _, st_cancel = run_case(folder, "midflight_disable_cancel", tracks_cancel, extra_env={
            "TRACK_DELAYS_JSON": json.dumps({f"c{i}.caf": 15.0 for i in range(3)}),
        }, wait_complete=False, on_started=trigger_disable)
        assert st_cancel["complete"] is None, f"Cancelled analysis must not overwrite /complete: {st_cancel['complete']}"
        print(f"4. Mid-flight disable cancels all 3 concurrent workers PASS (0/{len(started_pids)} orphans, /complete untouched)", flush=True)

        print("NativePerfR5ParallelCoordinatorSmoke ALL PASS", flush=True)


if __name__ == "__main__":
    main()
