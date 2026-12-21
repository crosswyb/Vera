#!/bin/zsh
set -euo pipefail
root="${0:A:h:h}"
if [[ $# != 1 ]]; then
  print -u2 "Pass the locally approved Community-1 directory with FBank.mlmodelc and Embedding.mlmodelc. No audio paths."
  exit 64
fi
tmp="$(mktemp -d "${TMPDIR:-/tmp}/vera-speaker-selected.XXXXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT
swiftc -parse-as-library -swift-version 5 -DVERA_SPEAKER_VAULT_LAB -target arm64-apple-macos26.0 \
  "$root/Sources/AudioCore/SpeakerPinnedModelLab.swift" \
  "$root/Sources/DesktopHost/SpeakerVault.swift" "$root/Sources/DesktopHost/SpeakerVaultLabBridge.swift" \
  "$root/Sources/DesktopHost/SpeakerSealedTrackAudio.swift" "$root/Sources/DesktopHost/SpeakerSelectedEmbeddingLab.swift" "$root/scripts/SpeakerSelectedSampleSmoke.swift" \
  -o "$tmp/probe"
"$tmp/probe" "$tmp" "$1"
