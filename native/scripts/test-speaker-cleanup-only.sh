#!/bin/zsh
set -euo pipefail
root="${0:A:h:h}"
if [[ $# != 2 ]]; then
    print -u2 "Pass Vera's Python and a checkout containing the offline cleanup tests."
    exit 64
fi
source "$root/scripts/_smoke_cache.sh"
vera_ensure_speaker_vault_obj "$root"

vera_build_cached_bin "SpeakerQACleanupOnlySmoke" 0 "-DVERA_SPEAKER_CLEANUP_TEST" "" \
    --objs "$VERA_SPEAKER_VAULT_OBJ" \
    --compile "$root/Sources/DesktopHost/SpeakerQACleanupOnly.swift" \
              "$root/scripts/SpeakerQACleanupOnlySmoke.swift" \
    --peers "$root/Sources/DesktopHost/SpeakerVault.swift"

cd "$2"
VERA_CLEANUP_TEST_EXECUTABLE="$VERA_CACHED_BIN" "$1" -m unittest tests.test_speaker_cleanup -v
