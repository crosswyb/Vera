#!/bin/zsh
set -euo pipefail
native_dir="${0:A:h:h}"
source "$native_dir/scripts/_smoke_cache.sh"
fixture_dir="$(mktemp -d "${TMPDIR:-/tmp}/zsjh-realtime-asr-smoke.XXXXXXXX")"
trap 'rm -rf -- "$fixture_dir"' EXIT
smoke_bin=""
vera_smoke_compile_audiocore "$native_dir" "RealtimeASREnhancementSmoke" \
  "$fixture_dir/RealtimeASREnhancementSmoke" smoke_bin -- \
  -parse-as-library -swift-version 5 -target arm64-apple-macos26.0 -- \
  "$native_dir/scripts/RealtimeASREnhancementSmoke.swift"
"$smoke_bin"
