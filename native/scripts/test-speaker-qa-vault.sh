#!/bin/zsh
set -euo pipefail
root="${0:A:h:h}"
if [[ $# != 2 && $# != 3 ]]; then
  print -u2 'Pass Vera Python, the clean candidate with the QA adapter, and optionally the approved local Community-1 models.'
  exit 64
fi
tmp="$(mktemp -d "${TMPDIR:-/tmp}/vera-speaker-qa-vault.XXXXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT
swiftc -parse-as-library -swift-version 5 -DVERA_SPEAKER_QA -DVERA_SPEAKER_VAULT_LAB -target arm64-apple-macos26.0 \
  "$root/Sources/AudioCore/SpeakerPinnedModelLab.swift" \
  "$root/Sources/DesktopHost/"Speaker{Vault,VaultLabBridge,SealedTrackAudio,SelectedEmbeddingLab,QAVaultCoordinator}.swift \
  "$root/scripts/SpeakerQAVaultCoordinatorSmoke.swift" -o "$tmp/native-coordinator"
"$1" "$root/scripts/SpeakerQAVaultCoordinatorSmoke.py" "$tmp/native-coordinator" "$2" "${@:3}"
