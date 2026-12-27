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
task_metallib_out="$task_native_dir/build/mlx.metallib"

task_has_metal_toolchain=0
if xcrun --find metal >/dev/null 2>&1 && xcrun --find metallib >/dev/null 2>&1; then
  task_metal_probe_dir="$(mktemp -d "${TMPDIR:-/tmp}/zsjh-metal-probe.XXXXXX")"
  if printf 'kernel void _zsjh_probe() {}\n' > "$task_metal_probe_dir/probe.metal" &&
     xcrun -sdk macosx metal -x metal -fno-fast-math -c "$task_metal_probe_dir/probe.metal" -o "$task_metal_probe_dir/probe.air" >/dev/null 2>&1 &&
     xcrun -sdk macosx metallib "$task_metal_probe_dir/probe.air" -o "$task_metal_probe_dir/probe.metallib" >/dev/null 2>&1; then
    task_has_metal_toolchain=1
  fi
  rm -rf -- "$task_metal_probe_dir"
fi

task_stamp="$task_native_dir/build/.qwen.stamp"
task_key=(/usr/bin/python3 "$task_project_dir/tools/build_fingerprint.py" --context "$(swiftc --version)|metal=${task_has_metal_toolchain}")
task_inputs=("$task_qwen_pkg/Sources" "$task_qwen_pkg/Package.swift" "$task_native_dir/scripts/build-qwen-asr.sh")
if [[ -f "$task_qwen_pkg/Package.resolved" ]]; then
  task_inputs+=("$task_qwen_pkg/Package.resolved")
fi
task_inputs+=("$task_out_bin" "$task_shaders_out")
task_metallib_ready=1
if [[ "$task_has_metal_toolchain" == "1" ]]; then
  task_inputs+=("$task_metallib_out")
  if [[ ! -s "$task_metallib_out" ]]; then
    task_metallib_ready=0
  fi
else
  # A cached JSON-only build must not stage an earlier toolchain's library.
  rm -f -- "$task_metallib_out"
fi
if [[ "${ZSJH_CLEAN_BUILD:-0}" != "1" && "${ZSJH_FORCE_QWEN_BUILD:-0}" != "1" && -x "$task_out_bin" && -s "$task_shaders_out" && "$task_metallib_ready" == "1" ]] &&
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
/usr/bin/python3 - "$task_kernels_dir" "$task_shaders_out" "$task_metallib_out" "$task_has_metal_toolchain" <<'PY'
import concurrent.futures
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

kernels_root = Path(sys.argv[1]).resolve()
out_path = Path(sys.argv[2])
metallib_out = Path(sys.argv[3])
has_metal_toolchain = sys.argv[4] == "1"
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
present_units = []
for rel in units:
    src = kernels_root / rel
    if src.is_file():
        bundle[rel] = expand_unit(src, set())
        present_units.append((rel, src))
if not bundle:
    raise RuntimeError("No MLX Metal kernels found to package.")

# Emit an optional static [kernelName: unitName] symbol index under a reserved key
# (preserving flat [String: String] JSON compatibility for all existing readers).
sys_include_re = re.compile(r'^\s*#\s*include\s*<[^>]+>\s*$', re.M)
host_name_re = re.compile(r'host_name\s*\(\s*((?:"[^"]*"\s*)+)\)')
str_lit_re = re.compile(r'"([^"]*)"')
kernel_fn_re = re.compile(r'(?:\[\[\s*kernel\s*\]\]|\bkernel\b)\s+void\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(')

def extract_unit_symbols(item):
    rel, expanded_src = item
    stripped = sys_include_re.sub("", expanded_src)
    try:
        proc = subprocess.run(
            ["clang", "-E", "-P", "-x", "c++", "-Wno-everything", "-"],
            input=stripped,
            text=True,
            capture_output=True,
            timeout=30,
        )
    except Exception:
        return rel, []
    text_out = proc.stdout if proc.returncode == 0 and proc.stdout else stripped
    found = set()
    for match in host_name_re.finditer(text_out):
        sym = "".join(str_lit_re.findall(match.group(1)))
        if sym:
            found.add(sym)
    for match in kernel_fn_re.finditer(text_out):
        found.add(match.group(1))
    return rel, sorted(found)

symbol_index = {}
index_workers = min(6, max(2, os.cpu_count() or 2))
with concurrent.futures.ThreadPoolExecutor(max_workers=index_workers) as pool:
    for rel, syms in pool.map(extract_unit_symbols, sorted(bundle.items())):
        for sym in syms:
            symbol_index.setdefault(sym, rel)
if symbol_index:
    bundle["__symbol_index__"] = json.dumps(symbol_index, sort_keys=True, separators=(",", ":"))

out_path.write_text(json.dumps(bundle, sort_keys=True), encoding="utf-8")

if has_metal_toolchain:
    with tempfile.TemporaryDirectory(prefix="zsjh-mlx-metallib-") as tmp_dir:
        tmp_root = Path(tmp_dir)

        def compile_one(idx_rel_src):
            idx, rel, src = idx_rel_src
            air_path = tmp_root / f"unit_{idx:02d}_{src.stem}.air"
            cmd = [
                "xcrun", "-sdk", "macosx", "metal",
                "-x", "metal",
                "-fno-fast-math",
                "-Wno-c++17-extensions",
                "-Wno-c++20-extensions",
                "-Wmetal-addr-spaces",
                "-I", str(cmlx_mlx_root),
                "-c", str(src),
                "-o", str(air_path),
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True)
            if proc.returncode != 0:
                raise RuntimeError(
                    f"Failed to compile Metal unit {rel} (exit={proc.returncode}):\n{proc.stderr}"
                )
            return air_path

        workers = min(6, max(2, os.cpu_count() or 2))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            air_files = list(
                pool.map(
                    compile_one,
                    [(i, rel, src) for i, (rel, src) in enumerate(present_units)],
                )
            )

        metallib_tmp = metallib_out.with_suffix(".metallib.tmp")
        link_cmd = [
            "xcrun", "-sdk", "macosx", "metallib",
            *[str(p) for p in air_files],
            "-o", str(metallib_tmp),
        ]
        proc = subprocess.run(link_cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            if metallib_tmp.exists():
                metallib_tmp.unlink()
            raise RuntimeError(
                f"Failed to link mlx.metallib (exit={proc.returncode}):\n{proc.stderr}"
            )
        os.replace(metallib_tmp, metallib_out)
PY

task_artifacts=("$task_out_bin" "$task_shaders_out")
if [[ -s "$task_metallib_out" ]]; then
  task_artifacts+=("$task_metallib_out")
fi
for task_artifact in "${task_artifacts[@]}"; do
  if LC_ALL=C /usr/bin/strings "$task_artifact" | /usr/bin/grep -E '/(Users|home)/[^/[:space:]]+/' >/dev/null; then
    print -u2 -- "$task_artifact contains a local build path; refusing to sign."
    exit 1
  fi
done
task_current_user="$(/usr/bin/id -un 2>/dev/null || true)"
if [[ -n "$task_current_user" && "$task_current_user" != "runner" && "$task_current_user" != "root" && ${#task_current_user} -gt 2 ]]; then
  for task_artifact in "${task_artifacts[@]}"; do
    if LC_ALL=C /usr/bin/strings "$task_artifact" | /usr/bin/grep -Fi -- "$task_current_user" >/dev/null; then
      print -u2 -- "$task_artifact contains local user identifier bytes; refusing to sign."
      exit 1
    fi
  done
fi

codesign --force --sign - --identifier com.zsjh.qwenasr "$task_out_bin"
"${task_key[@]}" --save "$task_stamp" "${task_inputs[@]}"
print -r -- "$task_out_bin"
