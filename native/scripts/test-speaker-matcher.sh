#!/bin/zsh
set -euo pipefail
root="${0:A:h:h}"
source "$root/scripts/_smoke_cache.sh"
tmp="$(mktemp -d "${TMPDIR:-/tmp}/vera-speaker-match.XXXXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT
sources=("$root/Sources/DesktopHost/SpeakerVault.swift" "$root/Sources/DesktopHost/SpeakerMatcher.swift" "$root/scripts/SpeakerMatcherSmoke.swift")
# Compile the release path separately to verify no fixture calibration is required
# or available to the ordinary host. Neither executable opens a keychain or files.
shipping_bin=""
fixture_bin=""
vera_smoke_compile "$root" "SpeakerMatcherSmoke-shipping" "$tmp/shipping" shipping_bin -- \
  -parse-as-library -swift-version 5 -target arm64-apple-macos26.0 -- "${sources[@]}"
"$shipping_bin"
vera_smoke_compile "$root" "SpeakerMatcherSmoke-fixture" "$tmp/fixture" fixture_bin -- \
  -parse-as-library -swift-version 5 -target arm64-apple-macos26.0 -D VERA_SPEAKER_MATCH_FIXTURE -- "${sources[@]}"
"$fixture_bin"
