#!/bin/zsh
set -euo pipefail
root="${0:A:h:h}"
source "$root/scripts/_smoke_cache.sh"
tmp="$(mktemp -d "${TMPDIR:-/tmp}/vera-speaker-live.XXXXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT
vera_smoke_cache_init "$root"
vera_build_cached_bin "SpeakerLiveMatchSelectionSmoke" 0 "-DVERA_SPEAKER_QA -DVERA_SPEAKER_MATCH_QA" "" \
  --compile "$root"/Sources/AudioCore/*.swift "$root/scripts/SpeakerLiveMatchSelectionSmoke.swift"
"$VERA_CACHED_BIN" "$tmp"
