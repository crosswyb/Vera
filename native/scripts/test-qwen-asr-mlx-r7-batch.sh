#!/bin/zsh
# Compile and run the Apple Silicon MLX GPU equivalence & performance smoke for 50WH R7 Qwen3-ASR
# offline batching + batched fuseProjections against a prebuilt mlx-swift release directory.
set -euo pipefail

task_native_dir="${0:A:h:h}"
task_qwen_src="$task_native_dir/QwenASR/Sources/ZSJHQwenASR"

task_mlx_build="${VERA_MLX_BUILD_DIR:-}"
if [[ -z "$task_mlx_build" ]]; then
  for task_cand in \
    "$task_native_dir/QwenASR/.build" \
    "$task_native_dir/../../main/native/QwenASR/.build" \
    "$task_native_dir/../../../main/native/QwenASR/.build"; do
    if [[ -d "$task_cand/arm64-apple-macosx/release/Modules" && -f "$task_cand/arm64-apple-macosx/release/ZSJHQwenASR.product/Objects.LinkFileList" ]]; then
      task_mlx_build="${task_cand:A}"
      break
    fi
  done
fi
if [[ -z "$task_mlx_build" ]]; then
  print -u2 -- "Prebuilt MLX release directory not found. Set VERA_MLX_BUILD_DIR or build native/QwenASR once."
  exit 2
fi

task_shaders_json="${ZSJH_MLX_SHADERS_JSON:-}"
if [[ -z "$task_shaders_json" ]]; then
  for task_cand in \
    "$task_native_dir/build/mlx-default-shaders.json" \
    "$task_native_dir/../../main/native/build/mlx-default-shaders.json" \
    "$task_native_dir/../../../main/native/build/mlx-default-shaders.json"; do
    if [[ -s "$task_cand" ]]; then
      task_shaders_json="${task_cand:A}"
      break
    fi
  done
fi
if [[ -z "$task_shaders_json" ]]; then
  print -u2 -- "mlx-default-shaders.json not found. Set ZSJH_MLX_SHADERS_JSON."
  exit 2
fi

task_rel="$task_mlx_build/arm64-apple-macosx/release"
task_sdk="$(xcrun --show-sdk-path)"
task_swift_lib="$(dirname "$(xcrun --find swiftc)")/../lib/swift/macosx"
task_work="$(mktemp -d "${TMPDIR:-/tmp}/vera-qwen-r7-mlx.XXXXXX")"
trap 'rm -rf -- "$task_work"' EXIT

grep -v '/ZSJHQwenASR.build/' "$task_rel/ZSJHQwenASR.product/Objects.LinkFileList" > "$task_work/mlx_objs.txt"

swiftc \
  -target arm64-apple-macosx26.0 \
  -O -whole-module-optimization \
  -swift-version 5 \
  -DSWIFT_PACKAGE -DSWIFT_MODULE_RESOURCE_BUNDLE_UNAVAILABLE \
  -I "$task_rel/Modules" \
  -Xcc -fmodule-map-file="$task_mlx_build/checkouts/swift-numerics/Sources/_NumericsShims/include/module.modulemap" \
  -Xcc -I"$task_mlx_build/checkouts/swift-numerics/Sources/_NumericsShims/include" \
  -Xcc -fmodule-map-file="$task_mlx_build/checkouts/mlx-swift/Source/Cmlx/include/module.modulemap" \
  -Xcc -I"$task_mlx_build/checkouts/mlx-swift/Source/Cmlx/include" \
  -sdk "$task_sdk" \
  -parse-as-library \
  -module-name ZSJHQwenASR \
  -c \
  "$task_qwen_src/AudioLoader.swift" \
  "$task_qwen_src/MelSpectrogram.swift" \
  "$task_qwen_src/MetalDefaultLibrary.swift" \
  "$task_qwen_src/Qwen3ASRModel.swift" \
  "$task_qwen_src/QwenBPETokenizer.swift" \
  "$task_native_dir/scripts/QwenASRMLXPerfR7BatchSmoke.swift" \
  -o "$task_work/smoke.o"

clang++ \
  -target arm64-apple-macosx26.0 \
  -isysroot "$task_sdk" \
  "$task_work/smoke.o" \
  @"$task_work/mlx_objs.txt" \
  -L"$task_swift_lib" \
  -Wl,-rpath,/usr/lib/swift \
  -framework AVFoundation -framework CoreMedia -framework Metal -framework Accelerate -framework Foundation \
  -o "$task_work/QwenASRMLXPerfR7BatchSmoke"

ZSJH_MLX_SHADERS_JSON="$task_shaders_json" "$task_work/QwenASRMLXPerfR7BatchSmoke"

# Verify ZSJHQwenASR/main.swift compiles and rejects >maxOfflineBatchSize items with batch_too_large before loading audio/model.
swiftc \
  -target arm64-apple-macosx26.0 \
  -O -whole-module-optimization \
  -swift-version 5 \
  -DSWIFT_PACKAGE -DSWIFT_MODULE_RESOURCE_BUNDLE_UNAVAILABLE \
  -I "$task_rel/Modules" \
  -Xcc -fmodule-map-file="$task_mlx_build/checkouts/swift-numerics/Sources/_NumericsShims/include/module.modulemap" \
  -Xcc -I"$task_mlx_build/checkouts/swift-numerics/Sources/_NumericsShims/include" \
  -Xcc -fmodule-map-file="$task_mlx_build/checkouts/mlx-swift/Source/Cmlx/include/module.modulemap" \
  -Xcc -I"$task_mlx_build/checkouts/mlx-swift/Source/Cmlx/include" \
  -sdk "$task_sdk" \
  -module-name ZSJHQwenASR \
  -c \
  "$task_qwen_src/AudioLoader.swift" \
  "$task_qwen_src/MelSpectrogram.swift" \
  "$task_qwen_src/MetalDefaultLibrary.swift" \
  "$task_qwen_src/Qwen3ASRModel.swift" \
  "$task_qwen_src/QwenBPETokenizer.swift" \
  "$task_qwen_src/main.swift" \
  -o "$task_work/worker.o"

clang++ \
  -target arm64-apple-macosx26.0 \
  -isysroot "$task_sdk" \
  "$task_work/worker.o" \
  @"$task_work/mlx_objs.txt" \
  -L"$task_swift_lib" \
  -Wl,-rpath,/usr/lib/swift \
  -framework AVFoundation -framework CoreMedia -framework Metal -framework Accelerate -framework Foundation \
  -o "$task_work/ZSJHQwenASR"

/usr/bin/python3 - "$task_work/ZSJHQwenASR" "$task_shaders_json" <<'PY'
import json, os, subprocess, sys

worker_bin, shaders_json = sys.argv[1], sys.argv[2]
env = os.environ.copy()
env["ZSJH_MLX_SHADERS_JSON"] = shaders_json
payload = (
    json.dumps({
        "id": "oversize-1",
        "op": "transcribe_batch",
        "model_dir": "/nonexistent-model-dir",
        "items": [{"audio_path": f"/nonexistent-{i}.wav"} for i in range(5)],
    }) + "\n" +
    json.dumps({"id": "sd-1", "op": "shutdown"}) + "\n"
)
proc = subprocess.run([worker_bin], input=payload, text=True, capture_output=True, env=env, timeout=15)
assert proc.returncode == 0, f"Worker exited {proc.returncode}: {proc.stderr}"
lines = [json.loads(l) for l in proc.stdout.splitlines() if l.strip()]
assert len(lines) >= 2, f"Unexpected worker output: {proc.stdout}"
assert lines[0]["id"] == "oversize-1" and lines[0]["ok"] is False and lines[0]["error_code"] == "batch_too_large", f"Expected batch_too_large, got {lines[0]}"
assert lines[1]["id"] == "sd-1" and lines[1]["ok"] is True, f"Shutdown failed: {lines[1]}"
print("[IPC Worker Gate] items.count=5 rejected with batch_too_large before model/audio load: PASS")
PY
