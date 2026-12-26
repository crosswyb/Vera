#!/bin/zsh
set -euo pipefail
root="${0:A:h:h}"
source "$root/scripts/_smoke_cache.sh"
vera_ensure_audiocore "$root"
vera_ensure_speaker_vault_obj "$root"

vera_build_cached_bin "SpeakerNativeSmoke" 1 "" "" \
  --objs "$VERA_SPEAKER_VAULT_OBJ" \
  --compile "$root/scripts/SpeakerNativeSmoke.swift" \
  --peers "$root/Sources/DesktopHost/SpeakerVault.swift"
"$VERA_CACHED_BIN"

vera_build_cached_bin "SpeakerTopologySmoke" 1 "" "" \
  --compile "$root/scripts/SpeakerTopologySmoke.swift"
"$VERA_CACHED_BIN"
