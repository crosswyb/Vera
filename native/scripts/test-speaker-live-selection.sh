#!/bin/zsh
set -euo pipefail
root="${0:A:h:h}"
source "$root/scripts/_smoke_cache.sh"
tmp="$(mktemp -d "${TMPDIR:-/tmp}/vera-speaker-live.XXXXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT
smoke_bin=""
vera_smoke_compile "$root" "SpeakerLiveMatchSelectionSmoke" "$tmp/live-selection" smoke_bin -- \
  -parse-as-library -swift-version 5 -target arm64-apple-macos26.0 \
  -D VERA_SPEAKER_QA -D VERA_SPEAKER_MATCH_QA -- \
  "$root"/Sources/AudioCore/*.swift \
  "$root/scripts/SpeakerLiveMatchSelectionSmoke.swift"
"$smoke_bin" "$tmp"
