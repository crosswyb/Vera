#!/bin/zsh
set -euo pipefail
root="${0:A:h:h}"
tmp="$(mktemp -d "${TMPDIR:-/tmp}/vera-speaker-native.XXXXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT
swiftc -parse-as-library -swift-version 5 -target arm64-apple-macos26.0 \
  "$root"/Sources/AudioCore/*.swift "$root/Sources/DesktopHost/SpeakerVault.swift" \
  "$root/scripts/SpeakerNativeSmoke.swift" -o "$tmp/native-smoke"
"$tmp/native-smoke"
swiftc -parse-as-library -swift-version 5 -target arm64-apple-macos26.0 \
  "$root/Sources/AudioCore/SpeakerPeerChannel.swift" "$root/scripts/SpeakerTopologySmoke.swift" -o "$tmp/ipc-smoke"
"$tmp/ipc-smoke"
