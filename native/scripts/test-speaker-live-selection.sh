#!/bin/zsh
set -euo pipefail
root="${0:A:h:h}"
tmp="$(mktemp -d "${TMPDIR:-/tmp}/vera-speaker-live.XXXXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT
swiftc -parse-as-library -swift-version 5 -target arm64-apple-macos26.0 \
  -D VERA_SPEAKER_QA -D VERA_SPEAKER_MATCH_QA "$root"/Sources/AudioCore/*.swift \
  "$root/scripts/SpeakerLiveMatchSelectionSmoke.swift" -o "$tmp/live-selection"
"$tmp/live-selection" "$tmp"
