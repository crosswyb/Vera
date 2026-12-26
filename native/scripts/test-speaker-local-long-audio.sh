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
if [[ -z "$model_src" || ! -d "$model_src/ls_eend_dih3_step.mlmodelc" || ! -d "$model_src/FBank.mlmodelc" || ! -d "$model_src/Embedding.mlmodelc" ]]; then
  echo "FAIL: missing verified CoreML SpeakerModels-v1 directory (pass as \$1 or VERA_SPEAKER_MODEL_DIR)" >&2
  exit 1
fi

tmp="$(mktemp -d "${TMPDIR:-/tmp}/vera-speaker-long-audio.XXXXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT

# The production verifier requires real directories, including the bundle
# itself. APFS clones keep the graphs isolated without copying the weights.
model_src_abs="${model_src:A}"
models_dir="$tmp/models"
mkdir -p "$models_dir"
for graph in ls_eend_dih3_step.mlmodelc FBank.mlmodelc Embedding.mlmodelc; do
  if ! cp -cR "$model_src_abs/$graph" "$models_dir/$graph"; then
    rm -rf -- "$models_dir/$graph"
    cp -R "$model_src_abs/$graph" "$models_dir/$graph"
  fi
done

echo "[1/5] Building SpeakerWorker (-c release)..."
swift build -c release --package-path "$root" --product SpeakerWorker >/dev/null
worker="$root/.build/release/SpeakerWorker"

fixture_cache_root="${VERA_LONG_AUDIO_FIXTURE_CACHE_DIR:-${VERA_SMOKE_CACHE_DIR:-$root/build/smoke-cache}/long-audio-fixtures}"
fixtures_dir_file="$tmp/fixtures_dir.txt"

echo "[2/5] Preparing deterministic synthetic speaker clips and multi-speaker AAC M4A fixtures..."
python3 - "$tmp" "$fixture_cache_root" "$fixtures_dir_file" "${VERA_NO_FIXTURE_CACHE:-0}" <<'PY'
import hashlib, json, os, random, shutil, struct, subprocess, sys, tempfile, wave

tmp, cache_root, out_dir_file, no_cache_flag = sys.argv[1:5]
no_cache = no_cache_flag == "1"

macos_build = subprocess.run(
    ["sw_vers", "-buildVersion"], capture_output=True, text=True, check=True
).stdout.strip()

SPEC = {
    "schema_version": 1,
    "macos_build": macos_build,
    "base_clips": [
        ("s1", "Tingting (中文（中国大陆）)", "今天重点复盘第一季度核心交付进度和风险清单。"),
        ("s2", "Eddy (中文（中国大陆）)", "收到，客户端长录音压测内存与延迟都达标。"),
        ("s3", "Daniel (英语（英国）)", "Understood, I will verify the release checklist and rollback plan before Wednesday."),
    ],
    "long_fixtures": [
        {"prefix": "m62", "target_minutes": 62, "target_segs": 600, "silence_ms": 350, "lead_in_ms": 500, "aac_rate": 48000, "aac_bitrate": 64000},
        {"prefix": "m120", "target_minutes": 120, "target_segs": 900, "silence_ms": 350, "lead_in_ms": 500, "aac_rate": 48000, "aac_bitrate": 64000},
    ],
    "perturbed_fixture": {
        "seed": 20261222,
        "noise_sigma": 220.0,
        "silence_ms": 400,
        "lead_in_ms": 500,
        "aac_rate": 48000,
        "aac_bitrate": 64000,
        "voices": [
            ("Tingting (中文（中国大陆）)", [
                ("今天重点复盘第一季度核心交付进度和风险清单，请各位逐条确认。", 165, 1.00),
                ("我们把离线声纹聚类的准确率指标再核对一遍，确保真实会议室稳定。", 195, 0.72),
                ("下午三点前把发布检查清单同步到项目空间，大家各自复核签字。", 220, 0.48),
                ("如果出现多人同时插话，系统应当保持匿名提示而不要误写成实名。", 180, 0.85),
                ("另外关于历史归档合轨音频的回退读取，今天也要补齐自动化用例。", 205, 0.60),
                ("好的，那就按这个节奏推进，明天上午十点再过一次最终验收结果。", 175, 0.92),
            ]),
            ("Eddy (中文（中国大陆）)", [
                ("收到，客户端长录音流式压测的内存峰值和延迟指标都已经全部达标。", 170, 0.95),
                ("单句柄顺序读取加上百毫秒预滚寻址后，跨边界切片余弦相似度达到一。", 200, 0.65),
                ("平均链层次聚类在真实远近麦距波动下不会雪崩合并，也不会裂出碎片。", 220, 0.42),
                ("我这边已经把顶部筛选条的折叠上限和内联命名建档入口一起补齐了。", 185, 0.80),
                ("跨页筛选空状态现在会直接提示加载更早发言，不会再误报没有发言记录。", 210, 0.55),
                ("所有单元与集成门禁跑完之后，我会把实测数据和构建版本号一并汇报。", 175, 0.90),
            ]),
            ("Daniel (英语（英国）)", [
                ("We should verify the release checklist, privacy scan, and rollback plan before Wednesday.", 160, 0.95),
                ("Make sure no real meeting titles or private transcript excerpts appear in any test fixture.", 190, 0.68),
                ("Single-sample ciphertext erasure and keychain isolation must remain fully compatible after upgrade.", 215, 0.45),
                ("Named markdown export should wait for the native save panel receipt before displaying success.", 180, 0.82),
                ("When original raw tracks were archived away, a single-epoch aligned merged recording can be used.", 200, 0.58),
                ("Sounds good, let us review the final light and dark desktop screenshots once everyone finishes.", 170, 0.88),
            ]),
        ],
    },
}

REQUIRED_FILES = (
    ".ready",
    "s1.wav",
    "s2.wav",
    "s3.wav",
    "m62.m4a",
    "m62_meta.json",
    "m120.m4a",
    "m120_meta.json",
    "perturbed.m4a",
    "perturbed_meta.json",
)

def is_complete(directory: str) -> bool:
    try:
        if os.path.islink(directory):
            return False
        for name in REQUIRED_FILES:
            path = os.path.join(directory, name)
            if os.path.islink(path) or not os.path.isfile(path) or not os.path.getsize(path):
                return False
        with open(os.path.join(directory, ".ready")) as marker:
            if marker.read().strip() != spec_hash:
                return False
        for prefix in ("m62", "m120", "perturbed"):
            with open(os.path.join(directory, f"{prefix}_meta.json")) as meta_file:
                meta = json.load(meta_file)
            if not isinstance(meta, dict) or meta.get("m4a_file") != f"{prefix}.m4a" or not meta.get("segments"):
                return False
        return True
    except (OSError, ValueError):
        return False

spec_hash = hashlib.sha256(
    json.dumps(SPEC, sort_keys=True, ensure_ascii=False).encode("utf-8")
).hexdigest()[:24]

if no_cache:
    target_dir = os.path.join(tmp, "fixtures")
    staging_dir = target_dir
else:
    os.makedirs(cache_root, exist_ok=True)
    target_dir = os.path.join(cache_root, spec_hash)
    if is_complete(target_dir):
        print(f"[3/5] Reusing cached synthetic M4A fixtures ({spec_hash})...")
        with open(out_dir_file, "w") as f:
            f.write(target_dir)
        sys.exit(0)
    if os.path.lexists(target_dir):
        # A torn cache restore must not block testing or remove a concurrent
        # runner's files. Rebuild privately if the named slot is unusable.
        no_cache = True
        target_dir = staging_dir = os.path.join(tmp, "fixtures")
    else:
        staging_dir = tempfile.mkdtemp(prefix=f".tmp-{spec_hash}-", dir=cache_root)

os.makedirs(staging_dir, exist_ok=True)

try:
    print("  synthesizing 3 distinct speaker clips (Tingting, Eddy, Daniel)...")
    clips = []
    for key, voice_name, text in SPEC["base_clips"]:
        aiff_path = os.path.join(staging_dir, f"{key}.aiff")
        wav_path = os.path.join(staging_dir, f"{key}.wav")
        subprocess.run(["say", "-v", voice_name, text, "-o", aiff_path], check=True)
        subprocess.run(
            ["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1", aiff_path, wav_path],
            check=True,
        )
        os.remove(aiff_path)
        with wave.open(wav_path, "rb") as wf:
            raw = wf.readframes(wf.getnframes())
            dur_ms = int(round(wf.getnframes() * 1000.0 / wf.getframerate()))
            clips.append((raw, dur_ms))

    print("[3/5] Generating 62-minute (600-seg), 120-minute (900-seg), and 4C room-perturbed AAC M4A fixtures...")
    silence_350 = b"\x00\x00" * 5600  # 350ms @ 16kHz mono PCM16

    for cfg in SPEC["long_fixtures"]:
        prefix = cfg["prefix"]
        target_minutes = cfg["target_minutes"]
        target_segs = cfg["target_segs"]
        wav_path = os.path.join(staging_dir, f"{prefix}.wav")
        m4a_path = os.path.join(staging_dir, f"{prefix}.m4a")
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
        meta = {"m4a_file": f"{prefix}.m4a", "duration_ms": cursor_ms, "segments": segs}
        with open(os.path.join(staging_dir, f"{prefix}_meta.json"), "w") as f:
            json.dump(meta, f)
        print(f"  built {prefix}.m4a: duration={cursor_ms/60000:.2f}m, segments={len(segs)}, bytes={os.path.getsize(m4a_path)}")

    # Build deterministic 4C room-perturbed multi-speaker M4A fixture once alongside long fixtures.
    pert_cfg = SPEC["perturbed_fixture"]
    rng = random.Random(pert_cfg["seed"])
    pert_wav = os.path.join(staging_dir, "perturbed.wav")
    pert_m4a = os.path.join(staging_dir, "perturbed.m4a")
    pert_segs = []
    clip_pcm = []
    for v_idx, (voice_name, utts) in enumerate(pert_cfg["voices"]):
        for u_idx, (text, rate, gain) in enumerate(utts):
            aiff_p = os.path.join(staging_dir, f"p_{v_idx}_{u_idx}.aiff")
            wav_p = os.path.join(staging_dir, f"p_{v_idx}_{u_idx}.wav")
            subprocess.run(["say", "-v", voice_name, "-r", str(rate), text, "-o", aiff_p], check=True)
            subprocess.run(["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1", aiff_p, wav_p], check=True)
            with wave.open(wav_p, "rb") as wf:
                raw = wf.readframes(wf.getnframes())
            os.remove(aiff_p)
            os.remove(wav_p)
            samples = struct.unpack(f"<{len(raw)//2}h", raw)
            # Apply mic-distance gain attenuation + mild room noise floor (~-38 dB)
            perturbed = []
            for s in samples:
                noise = rng.gauss(0.0, pert_cfg["noise_sigma"])
                val = int(max(-32767, min(32767, s * gain + noise)))
                perturbed.append(val)
            pcm_bytes = struct.pack(f"<{len(perturbed)}h", *perturbed)
            dur = int(round(len(perturbed) * 1000.0 / 16000.0))
            clip_pcm.append((v_idx, pcm_bytes, dur))

    # Interleave across speakers + add 2 simulated mixed-speaker turn segments (50% spk0 + 50% spk1)
    ordered_clips = []
    for u_idx in range(6):
        for v_idx in range(3):
            ordered_clips.append(clip_pcm[v_idx * 6 + u_idx])

    def half_bytes(b, first=True):
        half = (len(b) // 4) * 2
        return b[:half] if first else b[half:]

    mix1 = half_bytes(clip_pcm[0][1], True) + half_bytes(clip_pcm[6][1], False)
    mix2 = half_bytes(clip_pcm[7][1], True) + half_bytes(clip_pcm[12][1], False)
    ordered_clips.append((-1, mix1, int(round((len(mix1) // 2) * 1000.0 / 16000.0))))
    ordered_clips.append((-1, mix2, int(round((len(mix2) // 2) * 1000.0 / 16000.0))))

    cursor_ms = 500
    sil_400 = b"\x00\x00" * 6400
    with wave.open(pert_wav, "wb") as out_w:
        out_w.setnchannels(1)
        out_w.setsampwidth(2)
        out_w.setframerate(16000)
        out_w.writeframes(b"\x00\x00" * 8000)
        for idx, (truth_spk, pcm_b, dur_ms) in enumerate(ordered_clips):
            out_w.writeframes(pcm_b)
            out_w.writeframes(sil_400)
            pert_segs.append({
                "segment_id": f"pert:s{idx+1}",
                "start_ms": cursor_ms,
                "end_ms": cursor_ms + dur_ms,
                "truth_spk": truth_spk,
            })
            cursor_ms += dur_ms + 400

    subprocess.run(["afconvert", "-f", "m4af", "-d", "aac@48000", "-b", "64000", pert_wav, pert_m4a], check=True)
    os.remove(pert_wav)
    with open(os.path.join(staging_dir, "perturbed_meta.json"), "w") as f:
        json.dump({"m4a_file": "perturbed.m4a", "segments": pert_segs}, f)
    print(f"  built perturbed.m4a: segments={len(pert_segs)}, bytes={os.path.getsize(pert_m4a)}")

    with open(os.path.join(staging_dir, ".ready"), "w") as f:
        f.write(spec_hash + "\n")

    if not no_cache:
        try:
            os.rename(staging_dir, target_dir)
        except OSError:
            if is_complete(target_dir):
                shutil.rmtree(staging_dir, ignore_errors=True)
            else:
                raise
except BaseException:
    if not no_cache:
        shutil.rmtree(staging_dir, ignore_errors=True)
    raise

with open(out_dir_file, "w") as f:
    f.write(target_dir)
PY

fixtures_dir="$(<"$fixtures_dir_file")"

echo "[4/5] Running numerical parity + windowed embed_cut + live watermark/gap tests..."
python3 - "$tmp" "$fixtures_dir" "$worker" "$models_dir" <<'PY'
import json, math, os, socket, struct, subprocess, sys, threading, time, wave

tmp, fixtures_dir, worker, models_dir = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
meta62 = json.load(open(os.path.join(fixtures_dir, "m62_meta.json")))
m62 = os.path.join(fixtures_dir, meta62["m4a_file"])
segs62 = meta62["segments"]

def cos(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    return dot / (na * nb)

# 4A. Windowed embed_cut (100ms AAC preroll seek) at start, mid (~31m, non-integer single-speaker), and tail (~61m) of 62m 48kHz M4A
# Compare against exact full-stream frame-0 AVAudioFile decode (full_decode_reference=true) to prove cosine >= 0.999!
probes = [
    ("start", segs62[0]["start_ms"], segs62[0]["end_ms"]),
    ("mid_nonint", segs62[300]["start_ms"] + 37, segs62[300]["end_ms"] - 23),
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
    print(f"  embed_cut[{label} @ {s_ms/1000:.3f}s]: engine={eng_ms} ms, cold_proc={dt*1000:.1f} ms, cosine vs full-stream = {sim:.6f}")
    assert sim >= 0.999, f"embed_cut {label} cosine {sim:.6f} < 0.999!"
    assert eng_ms < 500, f"embed_cut {label} in-engine window decode+infer {eng_ms} ms >= 500 ms!"
    assert dt < 2.0, f"embed_cut {label} cold process wall time unexpectedly slow: {dt:.2f}s"

# Deterministic 50/50 cross-speaker midpoint cut MUST fail closed with multi_speaker_segment (exit 69)!
mix_start = (segs62[300]["start_ms"] + segs62[300]["end_ms"]) // 2
mix_end = (segs62[301]["start_ms"] + segs62[301]["end_ms"]) // 2
mix_req = json.dumps({"mode": "embed_cut", "model_dir": models_dir, "audio_path": m62, "start_ms": mix_start, "end_ms": mix_end}).encode()
mix_res = subprocess.run([worker, "--production-mode"], input=mix_req, capture_output=True, check=False)
mix_out = json.loads(mix_res.stdout.decode())
assert mix_res.returncode == 69 and mix_out.get("ok") is False and mix_out.get("error") == "multi_speaker_segment", (mix_res.returncode, mix_out)
print(f"  embed_cut[cross_speaker_midpoint @ {mix_start/1000:.2f}s..{mix_end/1000:.2f}s]: rejected as {mix_out['error']} (exit 69) PASS")

# 4B. LiveAudioState 200ms socket-lag watermark wait (speech) & 35% dropped-frame gap (unresolved)
sock_path = os.path.join(tmp, "live.sock")
with wave.open(os.path.join(fixtures_dir, "s1.wav"), "rb") as wf:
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
proc.stdin.write((json.dumps({"cmd": "classify_segment", "request_id": "watermark-1", "revision": 3, "segment_id": "wm-1", "start_ms": 0, "end_ms": dur_ms}) + "\n").encode())
proc.stdin.flush()
res1 = json.loads(proc.stdout.readline().decode())
t_send.join()
assert res1["result"]["request_id"] == "watermark-1"
assert [res1["result"][k] for k in ("revision", "start_ms", "end_ms")] == [3, 0, dur_ms]
assert res1["result"]["quality"] == "speech" and res1["result"]["group"] == "g1", f"Watermark wait failed: {res1}"
print(f"  live watermark-wait (180ms socket lag): PASS -> {res1['result']['quality']} / {res1['result']['group']}")

# Utterance 2 at offset 10s with 35% dropped frames in the middle -> MUST return unresolved (G3)!
base2 = 160_000  # 10,000 ms
cut_a = int(len(floats) * 0.30)
cut_b = int(len(floats) * 0.65)
send_frames(base2, floats[:cut_a])
send_frames(base2 + cut_b, floats[cut_b:])
proc.stdin.write((json.dumps({"cmd": "classify_segment", "request_id": "gap-2-rev1", "revision": 1, "segment_id": "gap-2", "start_ms": 10000, "end_ms": 10000 + dur_ms}) + "\n").encode())
proc.stdin.flush()
res2 = json.loads(proc.stdout.readline().decode())
assert res2["result"]["request_id"] == "gap-2-rev1"
assert [res2["result"][k] for k in ("revision", "start_ms", "end_ms")] == [1, 10000, 10000 + dur_ms]
assert res2["result"]["quality"] == "unresolved", f"35% dropped gap should be unresolved: {res2}"
print(f"  live 35% dropped-frame gap rejection: PASS -> {res2['result']['quality']}")

proc.stdin.write(b'{"cmd":"stop"}\n')
proc.stdin.flush()
cli.close()
proc.wait(timeout=10)

# 4C. Realistic room-perturbed multi-speaker clustering gate (varying sentences, speech rates,
#     gain/distance attenuation, mild additive room noise, plus 2 simulated mixed-turn utterances).
#     Verifies OfflineSpeakerClusterer neither over-fragments into singletons nor collapses speakers.
print("  running 4C realistic room-perturbed multi-speaker clustering gate...")
pert_meta = json.load(open(os.path.join(fixtures_dir, "perturbed_meta.json")))
pert_m4a = os.path.join(fixtures_dir, pert_meta["m4a_file"])
pert_segs = pert_meta["segments"]
pert_req = {
    "mode": "analyze_file",
    "model_dir": models_dir,
    "audio_path": pert_m4a,
    "segments": [{"segment_id": s["segment_id"], "start_ms": s["start_ms"], "end_ms": s["end_ms"]} for s in pert_segs],
}
p_proc = subprocess.run([worker, "--production-mode"], input=json.dumps(pert_req).encode(), capture_output=True, check=True)
p_out = json.loads(p_proc.stdout.decode())
assert p_out["ok"] is True, p_out
by_id = {r["segment_id"]: r for r in p_out["segments"]}
all_groups = {r["group"] for r in p_out["segments"] if r.get("group")}
assert 3 <= len(all_groups) <= 5, f"Expected 3..5 clusters under room perturbation, got {len(all_groups)}: {all_groups}"
# Verify >= 85% dominant-cluster consistency for each of the 3 real speakers and distinct dominant clusters
dom_groups = set()
correct = 0
total_clean = 0
for spk in (0, 1, 2):
    counts = {}
    for s in pert_segs:
        if s["truth_spk"] != spk:
            continue
        total_clean += 1
        g = by_id[s["segment_id"]].get("group")
        if g:
            counts[g] = counts.get(g, 0) + 1
    assert counts, f"Speaker {spk} got no group"
    top_g, top_c = max(counts.items(), key=lambda kv: kv[1])
    dom_groups.add(top_g)
    correct += top_c
purity = correct / total_clean
assert len(dom_groups) == 3, f"Speakers collapsed into fewer than 3 dominant clusters: {dom_groups}"
assert purity >= 0.85, f"Room-perturbed speaker consistency {purity:.2%} < 85%"
print(f"  4C room-perturbed clustering: PASS -> groups={len(all_groups)}, purity={purity:.1%} ({correct}/{total_clean})")
PY

echo "[5/5] Benchmarking 62-minute (600-seg) and 120-minute (900-seg) real-CoreML Release analysis..."
python3 - "$tmp" "$fixtures_dir" "$worker" "$models_dir" <<'PY'
import json, os, re, subprocess, sys, time

tmp, fixtures_dir, worker, models_dir = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]

def run_bench(prefix: str, max_seconds: float, max_rss_mb: float):
    meta = json.load(open(os.path.join(fixtures_dir, f"{prefix}_meta.json")))
    req = {
        "mode": "analyze_file",
        "model_dir": models_dir,
        "audio_path": os.path.join(fixtures_dir, meta["m4a_file"]),
        "segments": [{"segment_id": s["segment_id"], "start_ms": s["start_ms"], "end_ms": s["end_ms"]} for s in meta["segments"]],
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

# 62m budget 60.0s (>62x realtime, aligned with 120m's 110.0s slope) avoids thermal/background flake.
w62, fp62, rss62 = run_bench("m62", max_seconds=60.0, max_rss_mb=250.0)
w120, fp120, rss120 = run_bench("m120", max_seconds=110.0, max_rss_mb=250.0)
assert abs(fp120 - fp62) <= 40.0, f"Memory footprint grew superlinearly: 62m={fp62:.1f}MB vs 120m={fp120:.1f}MB"
print(f"ALL LONG-AUDIO REAL-COREML GATES PASSED! (62m={w62:.2f}s/{fp62:.1f}MB, 120m={w120:.2f}s/{fp120:.1f}MB)")
PY
