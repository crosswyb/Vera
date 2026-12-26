#!/bin/zsh
set -euo pipefail
task_native_dir="${0:A:h:h}"
task_invoked_project_dir="${0:a:h:h:h}"
task_project_dir="${task_native_dir:h}"
task_qwen_pkg="$task_native_dir/QwenASR"
task_home_dir="${HOME:-}"
mkdir -p "$task_native_dir/build"
task_out_bin="$task_native_dir/build/ZSJHQwenASR"
task_shaders_out="$task_native_dir/build/mlx-default-shaders.json"

task_stamp="$task_native_dir/build/.qwen.stamp"
task_key=(/usr/bin/python3 "$task_project_dir/tools/build_fingerprint.py" --context "$(swiftc --version)")
task_inputs=("$task_qwen_pkg/Sources" "$task_qwen_pkg/Package.swift" "$task_native_dir/scripts/build-qwen-asr.sh")
if [[ -f "$task_qwen_pkg/Package.resolved" ]]; then
  task_inputs+=("$task_qwen_pkg/Package.resolved")
fi
task_inputs+=("$task_out_bin" "$task_shaders_out")
if [[ "${ZSJH_CLEAN_BUILD:-0}" != "1" && "${ZSJH_FORCE_QWEN_BUILD:-0}" != "1" && -x "$task_out_bin" && -s "$task_shaders_out" ]] &&
    "${task_key[@]}" --check "$task_stamp" "${task_inputs[@]}"; then
  print -r -- "$task_out_bin"
  exit 0
fi

task_build_flags=(--build-system native -c release -Xswiftc -gnone)
for task_source_dir in "$task_invoked_project_dir" "$task_project_dir"; do
  task_build_flags+=(-Xswiftc -file-prefix-map -Xswiftc "$task_source_dir=/Vera")
  task_build_flags+=(-Xswiftc -debug-prefix-map -Xswiftc "$task_source_dir=/Vera")
  task_build_flags+=(-Xcc "-ffile-prefix-map=$task_source_dir=/Vera" -Xcc "-fdebug-prefix-map=$task_source_dir=/Vera")
  task_build_flags+=(-Xcxx "-ffile-prefix-map=$task_source_dir=/Vera" -Xcxx "-fdebug-prefix-map=$task_source_dir=/Vera")
done
if [[ -n "$task_home_dir" ]]; then
  task_build_flags+=(-Xswiftc -file-prefix-map -Xswiftc "$task_home_dir=/Builder")
  task_build_flags+=(-Xswiftc -debug-prefix-map -Xswiftc "$task_home_dir=/Builder")
  task_build_flags+=(-Xcc "-ffile-prefix-map=$task_home_dir=/Builder" -Xcc "-fdebug-prefix-map=$task_home_dir=/Builder")
  task_build_flags+=(-Xcxx "-ffile-prefix-map=$task_home_dir=/Builder" -Xcxx "-fdebug-prefix-map=$task_home_dir=/Builder")
fi

swift build --package-path "$task_qwen_pkg" "${task_build_flags[@]}"
task_bin_dir="$(swift build --build-system native --package-path "$task_qwen_pkg" -c release --show-bin-path)"
cp "$task_bin_dir/ZSJHQwenASR" "$task_out_bin"
chmod 0755 "$task_out_bin"
xcrun strip -S "$task_out_bin"

task_kernels_dir="$task_qwen_pkg/.build/checkouts/mlx-swift/Source/Cmlx/mlx/mlx/backend/metal/kernels"
/usr/bin/python3 - "$task_kernels_dir" "$task_shaders_out" <<'PY'
import json
import re
import sys
from pathlib import Path

kernels_root = Path(sys.argv[1]).resolve()
out_path = Path(sys.argv[2])
cmlx_mlx_root = kernels_root.parents[3]  # Source/Cmlx/mlx

units = [
    "arg_reduce.metal",
    "conv.metal",
    "dot.metal",
    "fence.metal",
    "gather_mm_offsets.metal",
    "layer_norm.metal",
    "random.metal",
    "rms_norm.metal",
    "rope.metal",
    "searchsorted.metal",
    "scaled_dot_product_attention.metal",
    "scaled_dot_product_attention_vjp.metal",
    "gated_delta_update.metal",
    "gated_delta_update_vjp.metal",
    "steel/attn/kernels/steel_attention.metal",
]

include_re = re.compile(r'^\s*#\s*include\s+"([^"]+)"\s*$')

def expand_unit(path: Path, seen: set[Path]) -> str:
    path = path.resolve()
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped == "#pragma once":
            if path in seen:
                return ""
            seen.add(path)
            continue
        match = include_re.match(line)
        if match:
            rel = match.group(1)
            candidate = (path.parent / rel).resolve()
            if not candidate.is_file():
                candidate = (cmlx_mlx_root / rel).resolve()
            if not candidate.is_file():
                candidate = (kernels_root / rel).resolve()
            if not candidate.is_file():
                raise FileNotFoundError(f"Missing Metal header {rel} included from {path.name}")
            if candidate in seen:
                continue
            out.append(expand_unit(candidate, seen))
        else:
            out.append(line)
    return "\n".join(out)

bundle = {}
for rel in units:
    src = kernels_root / rel
    if src.is_file():
        bundle[rel] = expand_unit(src, set())
if not bundle:
    raise RuntimeError("No MLX Metal kernels found to package.")
out_path.write_text(json.dumps(bundle, sort_keys=True), encoding="utf-8")
PY

for task_artifact in "$task_out_bin" "$task_shaders_out"; do
  if LC_ALL=C /usr/bin/strings "$task_artifact" | /usr/bin/grep -E '/(Users|home)/[^/[:space:]]+/' >/dev/null; then
    print -u2 -- "$task_artifact contains a local build path; refusing to sign."
    exit 1
  fi
done
task_current_user="$(/usr/bin/id -un 2>/dev/null || true)"
if [[ -n "$task_current_user" && "$task_current_user" != "runner" && "$task_current_user" != "root" && ${#task_current_user} -gt 2 ]]; then
  for task_artifact in "$task_out_bin" "$task_shaders_out"; do
    if LC_ALL=C /usr/bin/strings "$task_artifact" | /usr/bin/grep -Fi -- "$task_current_user" >/dev/null; then
      print -u2 -- "$task_artifact contains local user identifier bytes; refusing to sign."
      exit 1
    fi
  done
fi

codesign --force --sign - --identifier com.zsjh.qwenasr "$task_out_bin"
"${task_key[@]}" --save "$task_stamp" "${task_inputs[@]}"
print -r -- "$task_out_bin"
