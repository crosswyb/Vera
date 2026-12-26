#!/bin/zsh
set -euo pipefail
root="${0:A:h:h}"
source "$root/scripts/_smoke_cache.sh"
vera_ensure_speaker_vault_obj "$root"

# Compile the release path separately to verify no fixture calibration is required
# or available to the ordinary host. Neither executable opens a keychain or files.
vera_ensure_speaker_matcher_obj "$root" ""
shipping_matcher_obj="$VERA_SPEAKER_MATCHER_OBJ"
vera_build_cached_bin "SpeakerMatcherSmoke-shipping" 0 "" "" \
  --objs "$VERA_SPEAKER_VAULT_OBJ" "$shipping_matcher_obj" \
  --compile "$root/scripts/SpeakerMatcherSmoke.swift" \
  --peers "$root/Sources/DesktopHost/SpeakerVault.swift" "$root/Sources/DesktopHost/SpeakerMatcher.swift"
"$VERA_CACHED_BIN"

vera_ensure_speaker_matcher_obj "$root" "-DVERA_SPEAKER_MATCH_FIXTURE"
fixture_matcher_obj="$VERA_SPEAKER_MATCHER_OBJ"
vera_build_cached_bin "SpeakerMatcherSmoke-fixture" 0 "-DVERA_SPEAKER_MATCH_FIXTURE" "" \
  --objs "$VERA_SPEAKER_VAULT_OBJ" "$fixture_matcher_obj" \
  --compile "$root/scripts/SpeakerMatcherSmoke.swift" \
  --peers "$root/Sources/DesktopHost/SpeakerVault.swift" "$root/Sources/DesktopHost/SpeakerMatcher.swift"
"$VERA_CACHED_BIN"
