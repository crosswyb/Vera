#!/bin/zsh
set -euo pipefail
task_native_dir="${0:A:h:h}"
task_fixture_dir="$(mktemp -d "${TMPDIR:-/tmp}/vera-capture-finish.XXXXXXXX")"
trap 'rm -rf -- "$task_fixture_dir"' EXIT

task_compile_flags=(-parse-as-library -swift-version 5 -target arm64-apple-macos26.0)
task_base_sources=(
  "$task_native_dir"/Sources/AudioCore/*.swift
  "$task_native_dir/Sources/DesktopHost/VeraRelease.swift"
  "$task_native_dir/Sources/DesktopHost/VeraUpdatePackage.swift"
  "$task_native_dir/Sources/DesktopHost/VeraUpdateInstaller.swift"
  "$task_native_dir/Sources/DesktopHost/OriginalSaveStaging.swift"
  "$task_native_dir/Sources/DesktopHost/SpeakerVault.swift"
  "$task_native_dir/Sources/DesktopHost/SpeakerMatcher.swift"
  "$task_native_dir/Sources/DesktopHost/SpeakerLocalCoordinator.swift"
)
task_hash_inputs=(
  "${task_base_sources[@]}"
  "$task_native_dir/Sources/DesktopHost/DesktopHost.swift"
  "$task_native_dir/Sources/AudioHelper/AudioHelper.swift"
  "$task_native_dir/scripts/CaptureFinishSmoke.swift"
  "$task_native_dir/scripts/test-capture-finish.sh"
)

task_smoke_bin=""
task_cache_bin=""
if [[ "${VERA_NO_SMOKE_CACHE:-0}" != "1" ]]; then
  task_swiftc_version="$(swiftc --version 2>&1)"
  task_cache_key="$({
    print -r -- "vera-capture-finish-cache-v1"
    print -r -- "$task_swiftc_version"
    print -r -- "--flags--"
    for task_flag in "${task_compile_flags[@]}"; do
      print -r -- "$task_flag"
    done
    print -r -- "--files--"
    for task_input in "${task_hash_inputs[@]}"; do
      print -r -- "${task_input#$task_native_dir/}"
    done
    print -r -- "--sha256--"
    shasum -a 256 -- "${task_hash_inputs[@]}" | awk '{print $1}'
  } | shasum -a 256 | awk '{print $1}')"
  task_cache_dir="${VERA_SMOKE_CACHE_DIR:-$task_native_dir/build/smoke-cache}"
  task_cache_bin="$task_cache_dir/CaptureFinishSmoke-${task_cache_key:0:32}"
  if [[ -x "$task_cache_bin" ]]; then
    task_smoke_bin="$task_cache_bin"
  fi
fi

if [[ -z "$task_smoke_bin" ]]; then
  "${ZSJH_PYTHON:-python3}" - "$task_native_dir" "$task_fixture_dir" <<'PY'
from pathlib import Path
import sys

native, fixture = map(Path, sys.argv[1:])
source = (native / 'Sources/DesktopHost/DesktopHost.swift').read_text()
marker = '\n@main\nstruct DesktopHostMain {'
assert source.count(marker) == 1, 'Cannot isolate DesktopHost entry point'
source = source.split(marker)[0].replace('import AudioCore\n', '')
helper = (native / 'Sources/AudioHelper/AudioHelper.swift').read_text()
assert helper.count('struct AudioHelperMain {') == 1
helper = helper.split('@main')[0].replace('import AudioCore', '')
assert helper.count('let core = AudioCore()') == 1 and helper.count('includedProcessID: command.processID,') == 1
helper = helper.replace('let core = AudioCore()', 'let core = AudioCore(makeSource: { _, _ in fixtureHelperSource })')
helper = helper.replace('includedProcessID: command.processID,', 'transcribe: false, includedProcessID: command.processID,')
source += chr(10) + helper
(fixture / 'CaptureFinishFixture.swift').write_text(
    source + '\n' + (native / 'scripts/CaptureFinishSmoke.swift').read_text())
PY
  if [[ -n "$task_cache_bin" ]]; then
    mkdir -p "$task_cache_dir"
    task_tmp_bin="$(mktemp "$task_cache_dir/.CaptureFinishSmoke.tmp.XXXXXXXX")"
    if ! swiftc "${task_compile_flags[@]}" "${task_base_sources[@]}" \
      "$task_fixture_dir/CaptureFinishFixture.swift" -o "$task_tmp_bin"; then
      rm -f -- "$task_tmp_bin"
      exit 1
    fi
    mv -f -- "$task_tmp_bin" "$task_cache_bin"
    task_smoke_bin="$task_cache_bin"
  else
    task_smoke_bin="$task_fixture_dir/CaptureFinishSmoke"
    swiftc "${task_compile_flags[@]}" "${task_base_sources[@]}" \
      "$task_fixture_dir/CaptureFinishFixture.swift" -o "$task_smoke_bin"
  fi
fi

VERA_WORKBENCH_STATE_DIR="$task_fixture_dir/state" VERA_WORKBENCH_OUTPUT_ROOT="$task_fixture_dir/output" \
  "$task_smoke_bin" "$@"
