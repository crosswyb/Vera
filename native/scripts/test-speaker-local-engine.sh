#!/bin/zsh
set -euo pipefail

# Production local speaker engine verification:
# 1. Manifest + local suggestion matcher unit smoke (always runs, zero model download)
# 2. Optional real CoreML end-to-end diarization + enrollment + cross-codec check when a local
#    verified model cache directory is passed as $1 (e.g. contains ls-eend-coreml & speaker-diarization-coreml).

root="${0:A:h:h}"
tmp="$(mktemp -d "${TMPDIR:-/tmp}/vera-speaker-local-engine.XXXXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT

# 1. Swift manifest + matcher smoke via SwiftPM release/debug build artifacts
swift build --package-path "$root" --product SpeakerWorker >/dev/null

# Compile AudioCore module + SpeakerMatcher + Smoke directly to verify clean linkage without lab flags
audio_sources=("$root"/Sources/AudioCore/*.swift)
swiftc -parse-as-library -swift-version 5 -target arm64-apple-macos26.0 \
  -emit-module -emit-library -module-name AudioCore \
  -o "$tmp/libAudioCore.dylib" \
  -emit-module-path "$tmp/AudioCore.swiftmodule" \
  "${audio_sources[@]}"

swiftc -parse-as-library -swift-version 5 -target arm64-apple-macos26.0 \
  -I "$tmp" -L "$tmp" -lAudioCore -Xlinker -rpath -Xlinker "$tmp" \
  "$root/Sources/DesktopHost/SpeakerVault.swift" \
  "$root/Sources/DesktopHost/SpeakerMatcher.swift" \
  "$root/scripts/SpeakerLocalEngineSmoke.swift" \
  -o "$tmp/engine-smoke"
"$tmp/engine-smoke"

model_cache="${1:-}"
require_models="${2:-}"
if [[ -z "$model_cache" ]]; then
  if [[ "$require_models" == "--require-models" ]]; then
    echo "FAIL: --require-models specified but no local CoreML model cache provided" >&2
    exit 1
  fi
  echo "test-speaker-local-engine: unit smoke passed (pass local CoreML cache dir as \$1 to run real inference test)"
  exit 0
fi

# 2. Build an isolated verified model directory matching SpeakerModelManager's layout
models_dir="$tmp/models"
mkdir -p "$models_dir/ls_eend_dih3_step.mlmodelc" "$models_dir/FBank.mlmodelc" "$models_dir/Embedding.mlmodelc"
if [[ -d "$model_cache/ls_eend_dih3_step.mlmodelc" ]]; then
  cp -R "$model_cache/ls_eend_dih3_step.mlmodelc/." "$models_dir/ls_eend_dih3_step.mlmodelc/"
  cp -R "$model_cache/FBank.mlmodelc/." "$models_dir/FBank.mlmodelc/"
  cp -R "$model_cache/Embedding.mlmodelc/." "$models_dir/Embedding.mlmodelc/"
elif [[ -d "$model_cache/ls-eend-coreml/DIHARD III/ls_eend_dih3_step.mlmodelc" ]]; then
  cp -R "$model_cache/ls-eend-coreml/DIHARD III/ls_eend_dih3_step.mlmodelc/." "$models_dir/ls_eend_dih3_step.mlmodelc/"
  cp -R "$model_cache/speaker-diarization-coreml/FBank.mlmodelc/." "$models_dir/FBank.mlmodelc/"
  cp -R "$model_cache/speaker-diarization-coreml/Embedding.mlmodelc/." "$models_dir/Embedding.mlmodelc/"
else
  echo "FAIL: cannot find compiled CoreML bundles under $model_cache" >&2
  exit 1
fi
chmod -R go-w "$models_dir"

# Use the production ring and deterministic masks so overlap cannot mask a gap.
cat "$root/Sources/SpeakerWorker/ProductionEngine.swift" "$root/scripts/SpeakerWindowSmoke.swift" > "$tmp/WindowSmoke.swift"
swiftc -parse-as-library -swift-version 5 -target arm64-apple-macos26.0 \
  -I "$tmp" -L "$tmp" -lAudioCore -Xlinker -rpath -Xlinker "$tmp" \
  "$tmp/WindowSmoke.swift" -o "$tmp/window-smoke"
"$tmp/window-smoke" "$models_dir"

# 3. Synthesize 2-speaker Chinese PCM WAV + AAC M4A clips using macOS `say` (zero real user audio)
say -v "Tingting (中文（中国大陆）)" "今天我们重点复盘一下第一季度的核心交付进度和风险清单，请各位先看大盘数据。" -o "$tmp/s1a.aiff"
say -v "Eddy (中文（中国大陆）)" "收到，我这边补充一下客户端性能压测结果，目前内存占用和延迟都控制在目标阈值以内。" -o "$tmp/s2a.aiff"
say -v "Tingting (中文（中国大陆）)" "好的，那下周三之前我们再对一遍上线检查项，确保所有回滚预案都经过实战验证。" -o "$tmp/s1b.aiff"

afconvert -f WAVE -d LEI16@16000 -c 1 "$tmp/s1a.aiff" "$tmp/s1a.wav"
afconvert -f WAVE -d LEI16@16000 -c 1 "$tmp/s2a.aiff" "$tmp/s2a.wav"
afconvert -f WAVE -d LEI16@16000 -c 1 "$tmp/s1b.aiff" "$tmp/s1b.wav"
afconvert -f m4af -d aac "$tmp/s1a.wav" "$tmp/s1a.m4a"

python3 - "$tmp" <<'PY'
import json, math, os, subprocess, sys, wave

tmp = sys.argv[1]
clips = ["s1a.wav", "s2a.wav", "s1b.wav"]
frames = []
segs = []
cursor_ms = 500
silence_500 = b"\x00\x00" * 8000
frames.append(silence_500)
for idx, name in enumerate(clips, 1):
    with wave.open(os.path.join(tmp, name), "rb") as wf:
        data = wf.readframes(wf.getnframes())
        dur_ms = int(round(wf.getnframes() * 1000.0 / wf.getframerate()))
    segs.append({
        "segment_id": f"seg-{idx}",
        "start_ms": cursor_ms,
        "end_ms": cursor_ms + dur_ms,
    })
    frames.append(data)
    frames.append(silence_500)
    cursor_ms += dur_ms + 500

meeting_wav = os.path.join(tmp, "meeting.wav")
with wave.open(meeting_wav, "wb") as out:
    out.setnchannels(1)
    out.setsampwidth(2)
    out.setframerate(16000)
    out.writeframes(b"".join(frames))

with open(os.path.join(tmp, "analyze_req.json"), "w") as f:
    json.dump({
        "mode": "analyze_file",
        "model_dir": os.path.join(tmp, "models"),
        "audio_path": meeting_wav,
        "segments": segs,
    }, f)

with open(os.path.join(tmp, "embed_aac_req.json"), "w") as f:
    json.dump({
        "mode": "embed_cut",
        "model_dir": os.path.join(tmp, "models"),
        "audio_path": os.path.join(tmp, "s1a.m4a"),
        "start_ms": 0,
        "end_ms": 4500,
    }, f)
PY

worker="$root/.build/debug/SpeakerWorker"
analyze_out="$("$worker" --production-mode < "$tmp/analyze_req.json")"
embed_out="$("$worker" --production-mode < "$tmp/embed_aac_req.json")"

python3 - "$analyze_out" "$embed_out" <<'PY'
import json, math, sys

analyze = json.loads(sys.argv[1])
embed = json.loads(sys.argv[2])
assert analyze.get("ok") is True, f"analyze_file failed: {analyze}"
assert embed.get("ok") is True, f"embed_cut failed: {embed}"

by_id = {s["segment_id"]: s for s in analyze["segments"]}
assert by_id["seg-1"]["quality"] == "speech", by_id["seg-1"]
assert by_id["seg-2"]["quality"] == "speech", by_id["seg-2"]
assert by_id["seg-3"]["quality"] == "speech", by_id["seg-3"]
assert by_id["seg-1"]["group"] == by_id["seg-3"]["group"], f"Same speaker split! {by_id}"
assert by_id["seg-1"]["group"] != by_id["seg-2"]["group"], f"Different speakers collapsed! {by_id}"

g_s1 = by_id["seg-1"]["group"]
g_s2 = by_id["seg-2"]["group"]
e_s1 = by_id["seg-1"]["embedding"]
e_s2 = by_id["seg-2"]["embedding"]
e_aac = embed["embedding"]
assert len(e_s1) == 256 and len(e_aac) == 256, (len(e_s1), len(e_aac))

def cos(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    return dot / (na * nb)

same_cos = cos(e_s1, e_aac)
diff_cos = cos(e_s2, e_aac)
print(f"Real CoreML E2E OK: seg-1={g_s1}, seg-2={g_s2}, seg-3={by_id['seg-3']['group']}, cos(same PCM-AAC)={same_cos:.4f}, cos(diff)={diff_cos:.4f}")
assert same_cos >= 0.70, f"Cross-codec same-speaker cosine too low: {same_cos}"
assert diff_cos < 0.50, f"Different-speaker cosine too high: {diff_cos}"
PY
