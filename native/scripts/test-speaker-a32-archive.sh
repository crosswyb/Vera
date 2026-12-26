#!/bin/zsh
set -euo pipefail
root="${0:A:h:h}"
if [[ $# != 2 && $# != 3 ]]; then
  print -u2 "Pass Vera Python, the isolated backend checkout with archive receipts, and optionally approved Community-1 models."
  exit 64
fi
source "$root/scripts/_smoke_cache.sh"
vera_ensure_vault_lab_objs "$root" "-DVERA_SPEAKER_VAULT_LAB"

vera_build_cached_bin "SpeakerA32ArchiveSmoke" 0 "-DVERA_SPEAKER_VAULT_LAB" "" \
  --objs "${VERA_VAULT_LAB_OBJS[@]}" \
  --compile "$root/scripts/SpeakerA32ArchiveSmoke.swift" \
  --peers "${VERA_VAULT_LAB_PEERS[@]}"
exercise_bin="$VERA_CACHED_BIN"

vera_build_cached_bin "SpeakerVaultWireSmoke" 0 "-DVERA_SPEAKER_VAULT_LAB" "" \
  --objs "${VERA_VAULT_LAB_OBJS[@]}" \
  --compile "$root/scripts/SpeakerVaultWireSmoke.swift" \
  --peers "${VERA_VAULT_LAB_PEERS[@]}"
vault_bin="$VERA_CACHED_BIN"

cd "$2"
PYTHONPATH="$2" "$1" "$root/scripts/SpeakerA32ArchiveSmoke.py" "$exercise_bin" "$vault_bin" "${@:3}"
