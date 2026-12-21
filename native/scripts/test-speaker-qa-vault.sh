#!/bin/zsh
set -euo pipefail
root="${0:A:h:h}"
types=()
features=()
mode=()
if [[ ${1:-} == '--match' ]]; then
  shift
  features=(-DVERA_SPEAKER_MATCH_QA)
  types=("$root/Sources/DesktopHost/SpeakerMatcher.swift")
  mode=(--match)
fi
if [[ $# != 2 && $# != 3 ]]; then
  print -u2 'Pass [--match], Vera Python, the clean candidate with the QA adapter, and optionally the approved local Community-1 models.'
  exit 64
fi
if (( ${#mode} > 0 && $# != 3 )); then
  print -u2 '--match requires the approved local Community-1 graphs.'
  exit 64
fi
tmp="$(mktemp -d "${TMPDIR:-/tmp}/vera-speaker-qa-vault.XXXXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT
swiftc -parse-as-library -swift-version 5 -DVERA_SPEAKER_QA -DVERA_SPEAKER_VAULT_LAB "${features[@]}" -target arm64-apple-macos26.0 \
  "$root/Sources/AudioCore/SpeakerPinnedModelLab.swift" \
  "$root/Sources/DesktopHost/"Speaker{Vault,VaultLabBridge,SealedTrackAudio,SelectedEmbeddingLab,QAVaultCoordinator}.swift \
  "${types[@]}" \
  "$root/scripts/SpeakerQAVaultCoordinatorSmoke.swift" -o "$tmp/native-coordinator"
"$1" "$root/scripts/SpeakerQAVaultCoordinatorSmoke.py" "${mode[@]}" "$tmp/native-coordinator" "$2" "${@:3}"
