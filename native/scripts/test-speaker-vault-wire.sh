#!/bin/zsh
set -euo pipefail
root="${0:A:h:h}"
if [[ $# != 2 && $# != 3 ]]; then
  print -u2 "Pass Vera Python, isolated checkout with the profile API, and optionally the pinned Community-1 graphs directory."
  exit 64
fi
source "$root/scripts/_smoke_cache.sh"
tmp="$(mktemp -d "${TMPDIR:-/tmp}/vera-speaker-vault-wire.XXXXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT
vault_wire_bin=""
vera_smoke_compile "$root" "SpeakerVaultWireSmoke" "$tmp/vault-wire" vault_wire_bin -- \
  -parse-as-library -swift-version 5 -DVERA_SPEAKER_VAULT_LAB -target arm64-apple-macos26.0 -- \
  "$root/Sources/AudioCore/SpeakerPinnedModelLab.swift" \
  "$root/Sources/DesktopHost/SpeakerVault.swift" "$root/Sources/DesktopHost/SpeakerVaultLabBridge.swift" \
  "$root/Sources/DesktopHost/SpeakerSealedTrackAudio.swift" "$root/Sources/DesktopHost/SpeakerSelectedEmbeddingLab.swift" \
  "$root/scripts/SpeakerVaultWireSmoke.swift"
cd "$2"
PYTHONPATH="$2" "$1" "$root/scripts/SpeakerVaultWireSmoke.py" "$vault_wire_bin" "${@:3}"
