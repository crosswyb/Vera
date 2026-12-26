#!/bin/zsh
set -euo pipefail
root="${0:A:h:h}"
if [[ $# != 2 ]]; then
    print -u2 "Pass Vera's Python and a checkout containing the offline cleanup tests."
    exit 64
fi
source "$root/scripts/_smoke_cache.sh"
tmp="$(mktemp -d "${TMPDIR:-/tmp}/vera-speaker-cleanup-only.XXXXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT
cleanup_bin=""
vera_smoke_compile "$root" "SpeakerQACleanupOnlySmoke" "$tmp/cleanup-only" cleanup_bin -- \
    -parse-as-library -swift-version 5 -DVERA_SPEAKER_CLEANUP_TEST -target arm64-apple-macos26.0 -- \
    "$root/Sources/DesktopHost/SpeakerVault.swift" \
    "$root/Sources/DesktopHost/SpeakerQACleanupOnly.swift" \
    "$root/scripts/SpeakerQACleanupOnlySmoke.swift"
cd "$2"
VERA_CLEANUP_TEST_EXECUTABLE="$cleanup_bin" "$1" -m unittest tests.test_speaker_cleanup -v
