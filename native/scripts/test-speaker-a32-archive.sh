#!/bin/zsh
set -euo pipefail
root="${0:A:h:h}"
if [[ $# != 2 && $# != 3 ]]; then
  print -u2 "Pass Vera Python, the isolated backend checkout with archive receipts, and optionally approved Community-1 models."
  exit 64
fi
tmp="$(mktemp -d "${TMPDIR:-/tmp}/vera-speaker-a32.XXXXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT
sources=(
  "$root/Sources/AudioCore/SpeakerPinnedModelLab.swift"
  "$root/Sources/DesktopHost/SpeakerVault.swift" "$root/Sources/DesktopHost/SpeakerVaultLabBridge.swift"
  "$root/Sources/DesktopHost/SpeakerSealedTrackAudio.swift" "$root/Sources/DesktopHost/SpeakerSelectedEmbeddingLab.swift"
)
flags=(-parse-as-library -swift-version 5 -DVERA_SPEAKER_VAULT_LAB -target arm64-apple-macos26.0)
swiftc "${flags[@]}" "${sources[@]}" "$root/scripts/SpeakerA32ArchiveSmoke.swift" -o "$tmp/exercise"
swiftc "${flags[@]}" "${sources[@]}" "$root/scripts/SpeakerVaultWireSmoke.swift" -o "$tmp/native-vault"
cd "$2"
PYTHONPATH="$2" "$1" "$root/scripts/SpeakerA32ArchiveSmoke.py" "$tmp/exercise" "$tmp/native-vault" "${@:3}"
