#!/bin/zsh
set -euo pipefail
root="${0:A:h:h}"
if [[ $# != 2 && $# != 3 ]]; then
  print -u2 "Pass Vera Python, the isolated backend checkout with archive receipts, and optionally approved Community-1 models."
  exit 64
fi
source "$root/scripts/_smoke_cache.sh"
tmp="$(mktemp -d "${TMPDIR:-/tmp}/vera-speaker-a32.XXXXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT
sources=(
  "$root/Sources/AudioCore/SpeakerPinnedModelLab.swift"
  "$root/Sources/DesktopHost/SpeakerVault.swift" "$root/Sources/DesktopHost/SpeakerVaultLabBridge.swift"
  "$root/Sources/DesktopHost/SpeakerSealedTrackAudio.swift" "$root/Sources/DesktopHost/SpeakerSelectedEmbeddingLab.swift"
)
flags=(-parse-as-library -swift-version 5 -DVERA_SPEAKER_VAULT_LAB -target arm64-apple-macos26.0)
exercise_bin=""
native_vault_bin=""
vera_smoke_compile "$root" "SpeakerA32ArchiveSmoke" "$tmp/exercise" exercise_bin -- \
  "${flags[@]}" -- "${sources[@]}" "$root/scripts/SpeakerA32ArchiveSmoke.swift"
vera_smoke_compile "$root" "SpeakerVaultWireSmoke" "$tmp/native-vault" native_vault_bin -- \
  "${flags[@]}" -- "${sources[@]}" "$root/scripts/SpeakerVaultWireSmoke.swift"
cd "$2"
PYTHONPATH="$2" "$1" "$root/scripts/SpeakerA32ArchiveSmoke.py" "$exercise_bin" "$native_vault_bin" "${@:3}"
