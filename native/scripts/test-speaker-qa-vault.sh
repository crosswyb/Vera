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
stage=""
cleanup() {
  rm -rf -- "$tmp"
  [[ -n "$stage" ]] && rm -f -- "$stage"
}
trap cleanup EXIT
flags=(-parse-as-library -swift-version 5 -DVERA_SPEAKER_QA -DVERA_SPEAKER_VAULT_LAB "${features[@]}" -target arm64-apple-macos26.0)
sources=(
  "$root/Sources/AudioCore/SpeakerPinnedModelLab.swift"
  "$root/Sources/DesktopHost/"Speaker{Vault,VaultLabBridge,SealedTrackAudio,SelectedEmbeddingLab,QAVaultCoordinator}.swift
  "${types[@]}"
  "$root/scripts/SpeakerQAVaultCoordinatorSmoke.swift"
)
if [[ "${VERA_NO_SMOKE_CACHE:-0}" == "1" ]]; then
  bin="$tmp/native-coordinator"
  swiftc "${flags[@]}" "${sources[@]}" -o "$bin"
else
  cache_dir="$root/build/smoke-cache"
  mkdir -p "$cache_dir"
  cache_key="$({ swiftc --version; printf '%s\0' "${flags[@]}"; shasum -a 256 "${sources[@]}"; } | shasum -a 256 | awk '{print $1}')"
  bin="$cache_dir/speaker-qa-vault-${cache_key}"
  if [[ ! -x "$bin" ]]; then
    stage="$cache_dir/.speaker-qa-vault-${cache_key}.$$"
    swiftc "${flags[@]}" "${sources[@]}" -o "$stage"
    mv -f "$stage" "$bin"
    stage=""
  fi
fi
"$1" "$root/scripts/SpeakerQAVaultCoordinatorSmoke.py" "${mode[@]}" "$bin" "$2" "${@:3}"
