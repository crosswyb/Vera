#!/bin/zsh
set -euo pipefail
root="${0:A:h:h}"
if [[ $# != 2 ]]; then
    print -u2 "Pass Vera's Python and a checkout containing the offline cleanup tests."
    exit 64
fi
tmp="$(mktemp -d "${TMPDIR:-/tmp}/vera-speaker-cleanup-only.XXXXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT
swiftc -parse-as-library -swift-version 5 -DVERA_SPEAKER_CLEANUP_TEST -target arm64-apple-macos26.0 \
    "$root/Sources/DesktopHost/SpeakerVault.swift" \
    "$root/Sources/DesktopHost/SpeakerQACleanupOnly.swift" \
    "$root/scripts/SpeakerQACleanupOnlySmoke.swift" -o "$tmp/cleanup-only"
cd "$2"
VERA_CLEANUP_TEST_EXECUTABLE="$tmp/cleanup-only" "$1" -m unittest tests.test_speaker_cleanup -v
