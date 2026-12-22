#!/bin/zsh
set -euo pipefail

# Mandatory real-CoreML Release benchmark & numerical-parity gate (build 83 · Unit 2):
# - Fails hard (exit 1) if verified CoreML model directory ($1) is missing.
# - Builds SpeakerWorker in -c release (matching production build-desktop.sh).
# - Verifies:
#   1. Cross-boundary numerical equivalence & 100ms-preroll windowed embed_cut cosine >= 0.999 vs full decode
#   2. LiveAudioState 200ms socket-lag watermark wait (speech) & 35% dropped-frame gap (unresolved)
#   3. 62-minute / 600-segment multi-speaker synthetic .m4a (target < 45s) & embed_cut < 0.5s
#   4. 120-minute multi-speaker synthetic .m4a bounded memory (peak RSS < 250 MB) & linear scaling

root="${0:A:h:h}"
model_src="${1:-${VERA_SPEAKER_MODEL_DIR:-}}"
if [[ -z "$model_src" || ! -d "$model_src/ls_eend_dih3_step.mlmodelc" ]]; then
  echo "FAIL: missing verified CoreML SpeakerModels-v1 directory (pass as \$1 or VERA_SPEAKER_MODEL_DIR)" >&2
  exit 1
fi

tmp="$(mktemp -d "${TMPDIR:-/tmp}/vera-speaker-long-audio.XXXXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT

# Copy models read-only into isolated temp dir
models_dir="$tmp/models"
mkdir -p "$models_dir"
cp -R "$model_src/ls_eend_dih3_step.mlmodelc" "$models_dir/"
cp -R "$model_src/FBank.mlmodelc" "$models_dir/"
cp -R "$model_src/Embedding.mlmodelc" "$models_dir/"
chmod -R go-w "$models_dir"

echo "[1/5] Building SpeakerWorker (-c release)..."
swift build -c release --package-path "$root" --product SpeakerWorker >/dev/null
worker="$root/.build/release/SpeakerWorker"

echo "[2/5] Synthesizing 3-speaker Chinese clips (Tingting, Eddy, Grandpa)..."
say -v "Tingting (中文（中国大陆）)" "今天重点复盘第一季度核心交付进度和风险清单。" -o "$tmp/s1.aiff"
say -v "Eddy (中文（中国大陆）)" "收到，客户端长录音压测内存与延迟都达标。" -o "$tmp/s2.aiff"
say -v "Grandpa (中文（中国大陆）)" "好的，周三前复核上线检查项和回滚预案。" -o "$tmp/s3.aiff"

for k in s1 s2 s3; do
  afconvert -f WAVE -d LEI16@16000 -c 1 "$tmp/$k.aiff" "$tmp/$k.wav"
done

echo "[3/5] Generating 62-minute (600-seg) and 120-minute (900-seg) multi-speaker AAC M4A fixtures..."
python3 - "$tmp" <<'PY'
import json, os, subprocess, sys, wave

tmp = sys.argv[1]
clips = []
for name in ("s1.wav", "s2.wav", "s3.wav"):
    with wave.open(os.path.join(tmp, name), "rb") as wf:
        raw = wf.readframes(wf.getnframes())
        dur_ms = int(round(wf.getnframes() * 1000.0 / wf.getframerate()))
        clips.append((raw, dur_ms))

silence_350 = b"\x00\x00" * 5600  # 350ms @ 16kHz mono PCM16

def build_fixture(target_minutes: int, target_segs: int, prefix: str):
    wav_path = os.path.join(tmp, f"{prefix}.wav")
    m4a_path = os.path.join(tmp, f"{prefix}.m4a")
    target_ms = target_minutes * 60 * 1000
    segs = []
    cursor_ms = 500
    with wave.open(wav_path, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(16000)
        out.writeframes(b"\x00\x00" * 8000)  # 500ms lead-in
        idx = 0
        while cursor_ms < target_ms or len(segs) < target_segs:
            raw, dur_ms = clips[idx % 3]
            out.writeframes(raw)
            out.writeframes(silence_350)
            if len(segs) < target_segs:
                segs.append({
                    "segment_id": f"ep-{prefix}:mic-{prefix}:s{idx+1}",
                    "start_ms": cursor_ms,
                    "end_ms": cursor_ms + dur_ms,
                    "speaker_idx": idx % 3,
                })
            cursor_ms += dur_ms + 350
            idx += 1
    subprocess.run(
        ["afconvert", "-f", "m4af", "-d", "aac@48000", "-b", "64000", wav_path, m4a_path],
        check=True,
    )
    os.remove(wav_path)
    meta = {"m4a": m4a_path, "duration_ms": cursor_ms, "segments": segs}
    with open(os.path.join(tmp, f"{prefix}_meta.json"), "w") as f:
        json.dump(meta, f)
    print(f"  built {prefix}.m4a: duration={cursor_ms/60000:.2f}m, segments={len(segs)}, bytes={os.path.getsize(m4a_path)}")

build_fixture(62, 600, "m62")
build_fixture(120, 900, "m120")
PY

echo "[4/5] Running numerical parity + windowed embed_cut + live watermark/gap tests..."
python3 - "$tmp" "$worker" "$models_dir" <<'PY'
import json, math, os, socket, struct, subprocess, sys, threading, time, wave

tmp, worker, models_dir = sys.argv[1], sys.argv[2], sys.argv[3]
meta62 = json.load(open(os.path.join(tmp, "m62_meta.json")))
m62 = meta62["m4a"]
segs62 = meta62["segments"]

def cos(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    return dot / (na * nb)

# 4A. Windowed embed_cut (100ms AAC preroll seek) at start, mid (~31m, non-integer), and tail (~61m) of 62m 48kHz M4A
# Compare against exact full-stream frame-0 AVAudioFile decode (full_decode_reference=true) to prove cosine >= 0.999!
probes = [
    ("start", segs62[0]["start_ms"], segs62[0]["end_ms"]),
    ("mid_nonint", 1_863_420, 1_868_420),
    ("tail", segs62[-1]["start_ms"], segs62[-1]["end_ms"]),
]
for label, s_ms, e_ms in probes:
    t0 = time.monotonic()
    req = json.dumps({"mode": "embed_cut", "model_dir": models_dir, "audio_path": m62, "start_ms": s_ms, "end_ms": e_ms}).encode()
    res = subprocess.run([worker, "--production-mode"], input=req, capture_output=True, check=True)
    dt = time.monotonic() - t0
    out = json.loads(res.stdout.decode())
    assert out["ok"] is True, f"embed_cut {label} failed: {out}"
    ref_req = json.dumps({
        "mode": "embed_cut",
        "model_dir": models_dir,
        "audio_path": m62,
        "start_ms": s_ms,
        "end_ms": e_ms,
        "full_decode_reference": True,
    }).encode()
    ref_out = json.loads(subprocess.run([worker, "--production-mode"], input=ref_req, capture_output=True, check=True).stdout.decode())
    sim = cos(out["embedding"], ref_out["embedding"])
    eng_ms = out.get("engine_ms", 0)
    print(f"  embed_cut[{label} @ {s_ms/1000:.2f}s]: engine={eng_ms} ms, cold_proc={dt*1000:.1f} ms, cosine vs full-stream = {sim:.6f}")
    assert sim >= 0.999, f"embed_cut {label} cosine {sim:.6f} < 0.999!"
    assert eng_ms < 500, f"embed_cut {label} in-engine window decode+infer {eng_ms} ms >= 500 ms!"
    assert dt < 2.0, f"embed_cut {label} cold process wall time unexpectedly slow: {dt:.2f}s"

# 4B. LiveAudioState 200ms socket-lag watermark wait (speech) & 35% dropped-frame gap (unresolved)
sock_path = os.path.join(tmp, "live.sock")
with wave.open(os.path.join(tmp, "s1.wav"), "rb") as wf:
    pcm16 = wf.readframes(wf.getnframes())
floats = [x / 32768.0 for x in struct.unpack(f"<{len(pcm16)//2}h", pcm16)]
dur_ms = len(floats) * 1000 // 16000

proc = subprocess.Popen(
    [worker, "--production-mode", "--live-session"],
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
)
init_line = json.dumps({
    "mode": "live_session",
    "model_dir": models_dir,
    "capture_socket": sock_path,
    "host_pid": os.getpid(),
    "source_pid": os.getpid(),
    "authorized_start_frame": 0,
}) + "\n"
proc.stdin.write(init_line.encode())
proc.stdin.flush()
ready = json.loads(proc.stdout.readline().decode())
assert ready["type"] == "ready", ready

cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
cli.connect(sock_path)
MAGIC = 0x5653504B

def send_frames(start_frame: int, samples: list[float]):
    off = 0
    while off < len(samples):
        chunk = samples[off:off + 3200]
        hdr = struct.pack("<IQI", MAGIC, start_frame + off, len(chunk))
        body = struct.pack(f"<{len(chunk)}f", *chunk)
        cli.sendall(hdr + body)
        off += len(chunk)

# Send first half of utterance 1, issue classify_segment BEFORE second half arrives (180ms lag!) -> watermark waits & succeeds!
half = len(floats) // 2
send_frames(0, floats[:half])
def delayed_tail():
    time.sleep(0.18)
    send_frames(half, floats[half:])
t_send = threading.Thread(target=delayed_tail)
t_send.start()
proc.stdin.write((json.dumps({"cmd": "classify_segment", "segment_id": "wm-1", "start_ms": 0, "end_ms": dur_ms}) + "\n").encode())
proc.stdin.flush()
res1 = json.loads(proc.stdout.readline().decode())
t_send.join()
assert res1["result"]["quality"] == "speech" and res1["result"]["group"] == "g1", f"Watermark wait failed: {res1}"
print(f"  live watermark-wait (180ms socket lag): PASS -> {res1['result']['quality']} / {res1['result']['group']}")

# Utterance 2 at offset 10s with 35% dropped frames in the middle -> MUST return unresolved (G3)!
base2 = 160_000  # 10,000 ms
cut_a = int(len(floats) * 0.30)
cut_b = int(len(floats) * 0.65)
send_frames(base2, floats[:cut_a])
send_frames(base2 + cut_b, floats[cut_b:])
proc.stdin.write((json.dumps({"cmd": "classify_segment", "segment_id": "gap-2", "start_ms": 10000, "end_ms": 10000 + dur_ms}) + "\n").encode())
proc.stdin.flush()
res2 = json.loads(proc.stdout.readline().decode())
assert res2["result"]["quality"] == "unresolved", f"35% dropped gap should be unresolved: {res2}"
print(f"  live 35% dropped-frame gap rejection: PASS -> {res2['result']['quality']}")

proc.stdin.write(b'{"cmd":"stop"}\n')
proc.stdin.flush()
cli.close()
proc.wait(timeout=10)
PY

echo "[5/5] Benchmarking 62-minute (600-seg) and 120-minute (900-seg) real-CoreML Release analysis..."
python3 - "$tmp" "$worker" "$models_dir" <<'PY'
import json, os, re, subprocess, sys, time

tmp, worker, models_dir = sys.argv[1], sys.argv[2], sys.argv[3]

def run_bench(prefix: str, max_seconds: float, max_rss_mb: float):
    meta = json.load(open(os.path.join(tmp, f"{prefix}_meta.json")))
    req = {
        "mode": "analyze_file",
        "model_dir": models_dir,
        "audio_path": meta["m4a"],
        "segments": [{"segment_id": s["segment_id"], "start_ms": s["start_ms"], "end_ms": s["end_ms"]} for s in meta["segments"]],
        "cluster_threshold": 0.68,
    }
    req_path = os.path.join(tmp, f"{prefix}_req.json")
    with open(req_path, "w") as f:
        json.dump(req, f)

    t0 = time.monotonic()
    with open(req_path, "rb") as fin:
        proc = subprocess.run(["/usr/bin/time", "-l", worker, "--production-mode"], stdin=fin, capture_output=True)
    wall = time.monotonic() - t0
    assert proc.returncode == 0, f"{prefix} failed rc={proc.returncode}: {proc.stderr.decode()[:400]}"
    out = json.loads(proc.stdout.decode())
    assert out["ok"] is True, out
    assert len(out["segments"]) == len(meta["segments"]), (len(out["segments"]), len(meta["segments"]))

    stderr_txt = proc.stderr.decode(errors="replace")
    m_rss = re.search(r"(\d+)\s+maximum resident set size", stderr_txt)
    m_fp = re.search(r"(\d+)\s+peak memory footprint", stderr_txt)
    rss_mb = (int(m_rss.group(1)) / (1024 * 1024)) if m_rss else 0.0
    fp_mb = (int(m_fp.group(1)) / (1024 * 1024)) if m_fp else rss_mb
    groups = {s["group"] for s in out["segments"] if s.get("group")}
    speech_cnt = sum(1 for s in out["segments"] if s["quality"] == "speech")
    print(
        f"  [{prefix}] wall={wall:.2f}s (pass1={out.get('pass1_ms',0)/1000:.2f}s, pass2={out.get('pass2_ms',0)/1000:.2f}s), "
        f"peak_footprint={fp_mb:.1f} MB, max_rss={rss_mb:.1f} MB, segs={len(out['segments'])}, speech={speech_cnt}, groups={len(groups)}"
    )
    assert len(groups) == 3, f"Expected 3 distinct synthetic speakers, got {len(groups)}: {groups}"
    assert fp_mb <= max_rss_mb, f"{prefix} peak memory footprint {fp_mb:.1f} MB > {max_rss_mb} MB"
    assert wall <= max_seconds, f"{prefix} wall time {wall:.2f}s > {max_seconds}s"
    return wall, fp_mb, rss_mb

w62, fp62, rss62 = run_bench("m62", max_seconds=45.0, max_rss_mb=250.0)
w120, fp120, rss120 = run_bench("m120", max_seconds=110.0, max_rss_mb=250.0)
assert abs(fp120 - fp62) <= 40.0, f"Memory footprint grew superlinearly: 62m={fp62:.1f}MB vs 120m={fp120:.1f}MB"
print(f"ALL LONG-AUDIO REAL-COREML GATES PASSED! (62m={w62:.2f}s/{fp62:.1f}MB, 120m={w120:.2f}s/{fp120:.1f}MB)")
PY
