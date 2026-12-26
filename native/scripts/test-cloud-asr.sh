#!/bin/zsh
set -euo pipefail
native_dir="${0:A:h:h}"
fixture_dir="$(mktemp -d "${TMPDIR:-/tmp}/zsjh-asr-smoke.XXXXXXXX")"
trap 'rm -rf -- "$fixture_dir"' EXIT
if [[ "${VERA_SKIP_SWIFTPM_BUILD:-0}" != "1" ]]; then
  swift build --package-path "$native_dir" --target AudioCore >/dev/null
fi
bin_dir="$(swift build --package-path "$native_dir" --show-bin-path)"
if [[ -f "$bin_dir/libAudioCore.a" || -f "$bin_dir/libAudioCore.dylib" ]]; then
  audio_link_inputs=(-L "$bin_dir" -lAudioCore)
else
  audio_link_inputs=("$bin_dir"/AudioCore.build/*.swift.o(N))
  if (( ${#audio_link_inputs} == 0 )); then
    print -u2 "AudioCore build products are missing from $bin_dir"
    exit 1
  fi
fi
swiftc -parse-as-library -swift-version 5 -target arm64-apple-macos26.0 \
  -I "$bin_dir" -I "$bin_dir/Modules" "${audio_link_inputs[@]}" \
  "$native_dir/scripts/CloudASRSmoke.swift" \
  -o "$fixture_dir/CloudASRSmoke"
"$fixture_dir/CloudASRSmoke"
