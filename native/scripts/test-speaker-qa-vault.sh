#!/bin/zsh
set -euo pipefail
root="${0:A:h:h}"
source "$root/scripts/_smoke_cache.sh"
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

flags_str="-DVERA_SPEAKER_QA -DVERA_SPEAKER_VAULT_LAB"
if (( ${#features} > 0 )); then
  flags_str="${flags_str} ${features[*]}"
fi
vera_ensure_vault_lab_objs "$root" "$flags_str"
extra_objs=()
extra_peers=()
if (( ${#types} > 0 )); then
  # QA matching references the selected encoder generations and needs the
  # vault-lab peers as well as SpeakerVault when compiling the matcher.
  vera_ensure_obj "SpeakerMatcher" 0 "$flags_str" \
    "$root/Sources/DesktopHost/SpeakerMatcher.swift" "${VERA_VAULT_LAB_PEERS[@]}"
  extra_objs+=("$VERA_LAST_OBJ")
  extra_peers+=("$root/Sources/DesktopHost/SpeakerMatcher.swift")
fi

vera_build_cached_bin "SpeakerQAVaultCoordinatorSmoke" 0 "$flags_str" "" \
  --objs "${VERA_VAULT_LAB_OBJS[@]}" "${extra_objs[@]}" \
  --compile "$root/Sources/DesktopHost/SpeakerQAVaultCoordinator.swift" \
            "$root/scripts/SpeakerQAVaultCoordinatorSmoke.swift" \
  --peers "${VERA_VAULT_LAB_PEERS[@]}" "${extra_peers[@]}"

"$1" "$root/scripts/SpeakerQAVaultCoordinatorSmoke.py" "${mode[@]}" "$VERA_CACHED_BIN" "$2" "${@:3}"
