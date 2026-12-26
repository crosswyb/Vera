#!/bin/zsh
set -euo pipefail
root="${0:A:h:h}"
if [[ $# != 2 && $# != 3 ]]; then
  print -u2 "Pass Vera Python, isolated checkout with the profile API, and optionally the pinned Community-1 graphs directory."
  exit 64
fi
source "$root/scripts/_smoke_cache.sh"
vera_ensure_vault_lab_objs "$root" "-DVERA_SPEAKER_VAULT_LAB"

vera_build_cached_bin "SpeakerVaultWireSmoke" 0 "-DVERA_SPEAKER_VAULT_LAB" "" \
  --objs "${VERA_VAULT_LAB_OBJS[@]}" \
  --compile "$root/scripts/SpeakerVaultWireSmoke.swift" \
  --peers "${VERA_VAULT_LAB_PEERS[@]}"

cd "$2"
PYTHONPATH="$2" "$1" "$root/scripts/SpeakerVaultWireSmoke.py" "$VERA_CACHED_BIN" "${@:3}"
