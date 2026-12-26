#!/bin/zsh
set -euo pipefail
root="${0:A:h:h}"
if [[ $# != 1 ]]; then
  print -u2 "Pass the locally approved Community-1 directory with FBank.mlmodelc and Embedding.mlmodelc. No audio paths."
  exit 64
fi
tmp="$(mktemp -d "${TMPDIR:-/tmp}/vera-speaker-selected.XXXXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT
source "$root/scripts/_smoke_cache.sh"
vera_ensure_vault_lab_objs "$root" "-DVERA_SPEAKER_VAULT_LAB"
vera_build_cached_bin "SpeakerSelectedSampleSmoke" 0 "-DVERA_SPEAKER_VAULT_LAB" "" \
  --objs "${VERA_VAULT_LAB_OBJS[@]}" \
  --compile "$root/scripts/SpeakerSelectedSampleSmoke.swift" \
  --peers "${VERA_VAULT_LAB_PEERS[@]}"
"$VERA_CACHED_BIN" "$tmp" "$1"
