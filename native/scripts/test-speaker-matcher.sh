#!/bin/zsh
set -euo pipefail
root="${0:A:h:h}"
tmp="$(mktemp -d "${TMPDIR:-/tmp}/vera-speaker-match.XXXXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT
sources=("$root/Sources/DesktopHost/SpeakerVault.swift" "$root/Sources/DesktopHost/SpeakerMatcher.swift" "$root/scripts/SpeakerMatcherSmoke.swift")
# Compile the release path separately to verify no fixture calibration is required
# or available to the ordinary host. Neither executable opens a keychain or files.
swiftc -parse-as-library -swift-version 5 -target arm64-apple-macos26.0 "${sources[@]}" -o "$tmp/shipping"
"$tmp/shipping"
swiftc -parse-as-library -swift-version 5 -target arm64-apple-macos26.0 -D VERA_SPEAKER_MATCH_FIXTURE \
  "${sources[@]}" -o "$tmp/fixture"
"$tmp/fixture"
