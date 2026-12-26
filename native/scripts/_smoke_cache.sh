#!/bin/zsh
# Content-addressed build cache for native Swift smoke scripts under native/build/smoke-cache.
# Safe to source from native/scripts/test-*.sh OR invoke directly with `--prewarm`.

_vera_cache_die() {
  print -u2 -- "_smoke_cache: $*"
  exit 1
}

vera_smoke_cache_init() {
  local native_dir="$1"
  VERA_NATIVE_DIR="${native_dir:A}"
  VERA_SMOKE_CACHE_DIR="${VERA_SMOKE_CACHE_DIR:-$VERA_NATIVE_DIR/build/smoke-cache}"
  mkdir -p "$VERA_SMOKE_CACHE_DIR/bin" "$VERA_SMOKE_CACHE_DIR/obj" "$VERA_SMOKE_CACHE_DIR/locks"
  if [[ -z "${VERA_SDK_PATH:-}" ]]; then
    VERA_SDK_PATH="$(xcrun --show-sdk-path)"
  fi
  if [[ -z "${VERA_SWIFTC_VER:-}" ]]; then
    VERA_SWIFTC_VER="$(swiftc --version 2>&1 | head -n 2 | tr '\n' ' ')"
  fi
}

_vera_cache_hash() {
  local tag="$1"
  local extra="$2"
  shift 2
  {
    print -r -- "v1|${VERA_SWIFTC_VER}|${tag}|${extra}"
    if (( $# > 0 )); then
      /usr/bin/shasum -a 256 -- "$@" | awk '{print $1}'
    fi
  } | /usr/bin/shasum -a 256 | awk '{print substr($1, 1, 24)}'
}

_vera_cache_lock() {
  local lock_dir="$VERA_SMOKE_CACHE_DIR/locks/${1}.lock"
  local waited=0
  while ! mkdir "$lock_dir" 2>/dev/null; do
    if [[ -f "$lock_dir/pid" ]]; then
      local owner_pid
      owner_pid="$(cat "$lock_dir/pid" 2>/dev/null || true)"
      if [[ -n "$owner_pid" ]] && ! kill -0 "$owner_pid" 2>/dev/null; then
        rm -rf -- "$lock_dir" 2>/dev/null || true
        continue
      fi
    fi
    sleep 0.1
    waited=$(( waited + 1 ))
    if (( waited >= 1800 )); then
      rm -rf -- "$lock_dir" 2>/dev/null || true
      waited=0
    fi
  done
  print -r -- "$$" > "$lock_dir/pid" 2>/dev/null || true
}

_vera_cache_unlock() {
  local lock_dir="$VERA_SMOKE_CACHE_DIR/locks/${1}.lock"
  rm -rf -- "$lock_dir" 2>/dev/null || true
}

# Build or reuse libAudioCore.dylib + AudioCore.swiftmodule (with -enable-testing for @testable import AudioCore).
vera_ensure_audiocore() {
  local native_dir="$1"
  vera_smoke_cache_init "$native_dir"
  local -a audio_sources
  audio_sources=("$VERA_NATIVE_DIR"/Sources/AudioCore/*.swift(N))
  (( ${#audio_sources} > 0 )) || _vera_cache_die "No Sources/AudioCore/*.swift found"
  local ac_flags="-parse-as-library -swift-version 5 -enable-testing -target arm64-apple-macos26.0"
  local ac_key
  ac_key="$(_vera_cache_hash "audiocore" "$ac_flags" "${audio_sources[@]}")"
  local target_dir="$VERA_SMOKE_CACHE_DIR/audiocore-${ac_key}"

  if [[ ! -f "$target_dir/libAudioCore.dylib" || ! -f "$target_dir/AudioCore.swiftmodule" ]]; then
    _vera_cache_lock "audiocore-${ac_key}"
    if [[ ! -f "$target_dir/libAudioCore.dylib" || ! -f "$target_dir/AudioCore.swiftmodule" ]]; then
      local tmp_dir="$VERA_SMOKE_CACHE_DIR/.tmp-audiocore-${ac_key}-$$-${RANDOM}"
      mkdir -p "$tmp_dir"
      if ! swiftc -parse-as-library -swift-version 5 -enable-testing -target arm64-apple-macos26.0 \
        -emit-module -emit-library -module-name AudioCore \
        -Xlinker -install_name -Xlinker @rpath/libAudioCore.dylib \
        -o "$tmp_dir/libAudioCore.dylib" \
        -emit-module-path "$tmp_dir/AudioCore.swiftmodule" \
        "${audio_sources[@]}"; then
        rm -rf -- "$tmp_dir"
        _vera_cache_unlock "audiocore-${ac_key}"
        return 1
      fi
      if [[ -d "$target_dir" ]]; then
        rm -rf -- "$tmp_dir"
      else
        mv "$tmp_dir" "$target_dir"
      fi
    fi
    _vera_cache_unlock "audiocore-${ac_key}"
  fi

  VERA_AUDIOCORE_KEY="$ac_key"
  VERA_AUDIOCORE_DIR="$target_dir"
  VERA_AUDIOCORE_INCLUDE_FLAGS=(-I "$VERA_AUDIOCORE_DIR")
  VERA_AUDIOCORE_LINK_FLAGS=(
    -L "$VERA_AUDIOCORE_DIR" -lAudioCore
    -Xlinker -rpath -Xlinker "@executable_path/../audiocore-${ac_key}"
    -Xlinker -rpath -Xlinker "$VERA_AUDIOCORE_DIR"
  )
}

# Build or reuse a single-file Mach-O object compiled into module SmokeMain via `swiftc -frontend -c -primary-file`.
# Usage: vera_ensure_obj <tag> <use_audiocore:0|1> <flags_str> <primary_file> [peer_files...]
# Sets VERA_LAST_OBJ.
vera_ensure_obj() {
  local obj_tag="$1"
  local use_ac="$2"
  local flags_str="$3"
  local primary_file="$4"
  shift 4
  local -a peer_files=("$@")

  local ac_sig=""
  local -a ac_inc=()
  if [[ "$use_ac" == "1" ]]; then
    vera_ensure_audiocore "$VERA_NATIVE_DIR"
    ac_sig="ac:${VERA_AUDIOCORE_KEY}"
    ac_inc=("${VERA_AUDIOCORE_INCLUDE_FLAGS[@]}")
  fi

  local -a extra_flags=()
  if [[ -n "$flags_str" ]]; then
    extra_flags=(${=flags_str})
  fi

  local obj_key
  obj_key="$(_vera_cache_hash "obj:${obj_tag}" "${ac_sig}|${flags_str}" "$primary_file" "${peer_files[@]}")"
  local final_obj="$VERA_SMOKE_CACHE_DIR/obj/${obj_tag}-${obj_key}.o"

  if [[ ! -f "$final_obj" ]]; then
    _vera_cache_lock "obj-${obj_tag}-${obj_key}"
    if [[ ! -f "$final_obj" ]]; then
      local tmp_obj="$VERA_SMOKE_CACHE_DIR/obj/.tmp-${obj_tag}-${obj_key}-$$-${RANDOM}.o"
      if ! swiftc -frontend -c -parse-as-library -swift-version 5 \
        -sdk "$VERA_SDK_PATH" -target arm64-apple-macos26.0 -module-name SmokeMain \
        "${ac_inc[@]}" "${extra_flags[@]}" \
        -primary-file "$primary_file" "${peer_files[@]}" -o "$tmp_obj"; then
        rm -f -- "$tmp_obj"
        _vera_cache_unlock "obj-${obj_tag}-${obj_key}"
        return 1
      fi
      mv -f -- "$tmp_obj" "$final_obj"
    fi
    _vera_cache_unlock "obj-${obj_tag}-${obj_key}"
  fi
  VERA_LAST_OBJ="$final_obj"
}

vera_ensure_speaker_vault_obj() {
  vera_smoke_cache_init "$1"
  vera_ensure_obj "SpeakerVault" 0 "" "$VERA_NATIVE_DIR/Sources/DesktopHost/SpeakerVault.swift"
  VERA_SPEAKER_VAULT_OBJ="$VERA_LAST_OBJ"
}

vera_ensure_speaker_matcher_obj() {
  local native_dir="$1"
  local flags_str="${2:-}"
  vera_smoke_cache_init "$native_dir"
  vera_ensure_obj "SpeakerMatcher" 0 "$flags_str" \
    "$VERA_NATIVE_DIR/Sources/DesktopHost/SpeakerMatcher.swift" \
    "$VERA_NATIVE_DIR/Sources/DesktopHost/SpeakerVault.swift"
  VERA_SPEAKER_MATCHER_OBJ="$VERA_LAST_OBJ"
}

vera_ensure_desktop_support_objs() {
  local native_dir="$1"
  vera_smoke_cache_init "$native_dir"
  local dh="$VERA_NATIVE_DIR/Sources/DesktopHost"
  vera_ensure_obj "VeraRelease" 0 "" "$dh/VeraRelease.swift" "$dh/VeraUpdatePackage.swift"
  VERA_RELEASE_OBJ="$VERA_LAST_OBJ"
  vera_ensure_obj "VeraUpdatePackage" 0 "" "$dh/VeraUpdatePackage.swift" "$dh/VeraRelease.swift"
  VERA_UPDATE_PKG_OBJ="$VERA_LAST_OBJ"
  vera_ensure_obj "VeraUpdateInstaller" 0 "" "$dh/VeraUpdateInstaller.swift" "$dh/VeraRelease.swift" "$dh/VeraUpdatePackage.swift"
  VERA_UPDATE_INST_OBJ="$VERA_LAST_OBJ"
  vera_ensure_obj "OriginalSaveStaging" 0 "" "$dh/OriginalSaveStaging.swift"
  VERA_ORIG_STAGE_OBJ="$VERA_LAST_OBJ"
}

vera_ensure_vault_lab_objs() {
  local native_dir="$1"
  local flags_str="${2:--DVERA_SPEAKER_VAULT_LAB}"
  vera_smoke_cache_init "$native_dir"
  local dh="$VERA_NATIVE_DIR/Sources/DesktopHost"
  local ac="$VERA_NATIVE_DIR/Sources/AudioCore"
  local -a lab_peers=(
    "$ac/SpeakerPinnedModelLab.swift"
    "$dh/SpeakerVault.swift"
    "$dh/SpeakerVaultLabBridge.swift"
    "$dh/SpeakerSealedTrackAudio.swift"
    "$dh/SpeakerSelectedEmbeddingLab.swift"
  )
  vera_ensure_speaker_vault_obj "$native_dir"
  vera_ensure_obj "SpeakerPinnedModelLab" 0 "$flags_str" "$ac/SpeakerPinnedModelLab.swift" \
    "$dh/SpeakerVault.swift" "$dh/SpeakerVaultLabBridge.swift" "$dh/SpeakerSealedTrackAudio.swift" "$dh/SpeakerSelectedEmbeddingLab.swift"
  local o_pinned="$VERA_LAST_OBJ"
  vera_ensure_obj "SpeakerVaultLabBridge" 0 "$flags_str" "$dh/SpeakerVaultLabBridge.swift" \
    "$ac/SpeakerPinnedModelLab.swift" "$dh/SpeakerVault.swift" "$dh/SpeakerSealedTrackAudio.swift" "$dh/SpeakerSelectedEmbeddingLab.swift"
  local o_bridge="$VERA_LAST_OBJ"
  vera_ensure_obj "SpeakerSealedTrackAudio" 0 "$flags_str" "$dh/SpeakerSealedTrackAudio.swift" \
    "$ac/SpeakerPinnedModelLab.swift" "$dh/SpeakerVault.swift" "$dh/SpeakerVaultLabBridge.swift" "$dh/SpeakerSelectedEmbeddingLab.swift"
  local o_sealed="$VERA_LAST_OBJ"
  vera_ensure_obj "SpeakerSelectedEmbeddingLab" 0 "$flags_str" "$dh/SpeakerSelectedEmbeddingLab.swift" \
    "$ac/SpeakerPinnedModelLab.swift" "$dh/SpeakerVault.swift" "$dh/SpeakerVaultLabBridge.swift" "$dh/SpeakerSealedTrackAudio.swift"
  local o_embed="$VERA_LAST_OBJ"
  VERA_VAULT_LAB_OBJS=("$VERA_SPEAKER_VAULT_OBJ" "$o_pinned" "$o_bridge" "$o_sealed" "$o_embed")
  VERA_VAULT_LAB_PEERS=("${lab_peers[@]}")
}

# Build or reuse a content-addressed smoke executable under native/build/smoke-cache/bin/.
# Usage:
#   vera_build_cached_bin <bin_name> <use_audiocore:0|1> <flags_str> <codesign_id> \
#     --objs <o1 ...> --compile <src1 ...> --peers <peer1 ...>
# Sets VERA_CACHED_BIN.
vera_build_cached_bin() {
  local bin_name="$1"
  local use_ac="$2"
  local flags_str="$3"
  local codesign_id="$4"
  shift 4

  local -a prebuilt_objs=()
  local -a compile_files=()
  local -a peer_files=()
  local section=""
  while (( $# > 0 )); do
    case "$1" in
      --objs) section="objs" ;;
      --compile) section="compile" ;;
      --peers) section="peers" ;;
      *)
        case "$section" in
          objs) prebuilt_objs+=("$1") ;;
          compile) compile_files+=("$1") ;;
          peers) peer_files+=("$1") ;;
          *) _vera_cache_die "Unexpected argument before section flag: $1" ;;
        esac
        ;;
    esac
    shift
  done

  local ac_sig=""
  local -a ac_inc=()
  local -a ac_link=()
  if [[ "$use_ac" == "1" ]]; then
    vera_ensure_audiocore "$VERA_NATIVE_DIR"
    ac_sig="ac:${VERA_AUDIOCORE_KEY}"
    ac_inc=("${VERA_AUDIOCORE_INCLUDE_FLAGS[@]}")
    ac_link=("${VERA_AUDIOCORE_LINK_FLAGS[@]}")
  fi

  local -a extra_flags=()
  if [[ -n "$flags_str" ]]; then
    extra_flags=(${=flags_str})
  fi

  local obj_sig=""
  local o
  for o in "${prebuilt_objs[@]}"; do
    obj_sig+="|${o:t}"
  done

  local bin_key
  bin_key="$(_vera_cache_hash "bin:${bin_name}" "${ac_sig}|${flags_str}|cs:${codesign_id}${obj_sig}" "${compile_files[@]}" "${peer_files[@]}")"
  local final_bin="$VERA_SMOKE_CACHE_DIR/bin/${bin_name}-${bin_key}"

  if [[ ! -x "$final_bin" ]]; then
    _vera_cache_lock "bin-${bin_name}-${bin_key}"
    if [[ ! -x "$final_bin" ]]; then
      local tmp_dir="$VERA_SMOKE_CACHE_DIR/bin/.tmp-${bin_name}-${bin_key}-$$-${RANDOM}"
      mkdir -p "$tmp_dir"
      local tmp_bin="$tmp_dir/${bin_name}"
      if (( ${#prebuilt_objs} == 0 )); then
        if ! swiftc -parse-as-library -swift-version 5 -target arm64-apple-macos26.0 -module-name SmokeMain \
          "${ac_inc[@]}" "${extra_flags[@]}" "${compile_files[@]}" "${ac_link[@]}" -o "$tmp_bin"; then
          rm -rf -- "$tmp_dir"
          _vera_cache_unlock "bin-${bin_name}-${bin_key}"
          return 1
        fi
      else
        local -a part_objs=()
        local idx=0
        local f other
        for f in "${compile_files[@]}"; do
          idx=$(( idx + 1 ))
          local part_o="$tmp_dir/part_${idx}.o"
          local -a all_peers=("${peer_files[@]}")
          for other in "${compile_files[@]}"; do
            [[ "$other" == "$f" ]] || all_peers+=("$other")
          done
          if ! swiftc -frontend -c -parse-as-library -swift-version 5 \
            -sdk "$VERA_SDK_PATH" -target arm64-apple-macos26.0 -module-name SmokeMain \
            "${ac_inc[@]}" "${extra_flags[@]}" \
            -primary-file "$f" "${all_peers[@]}" -o "$part_o"; then
            rm -rf -- "$tmp_dir"
            _vera_cache_unlock "bin-${bin_name}-${bin_key}"
            return 1
          fi
          part_objs+=("$part_o")
        done
        if ! swiftc -target arm64-apple-macos26.0 \
          "${prebuilt_objs[@]}" "${part_objs[@]}" "${ac_link[@]}" -o "$tmp_bin"; then
          rm -rf -- "$tmp_dir"
          _vera_cache_unlock "bin-${bin_name}-${bin_key}"
          return 1
        fi
      fi
      if [[ -n "$codesign_id" ]]; then
        if ! codesign --force --sign - --identifier "$codesign_id" "$tmp_bin" >/dev/null 2>&1; then
          rm -rf -- "$tmp_dir"
          _vera_cache_unlock "bin-${bin_name}-${bin_key}"
          return 1
        fi
      fi
      mv -f -- "$tmp_bin" "$final_bin"
      rm -rf -- "$tmp_dir"
    fi
    _vera_cache_unlock "bin-${bin_name}-${bin_key}"
  fi

  VERA_CACHED_BIN="$final_bin"
}

vera_smoke_cache_prewarm() {
  local native_dir="$1"
  vera_smoke_cache_init "$native_dir"
  vera_ensure_audiocore "$VERA_NATIVE_DIR"
  vera_ensure_speaker_vault_obj "$VERA_NATIVE_DIR"
  vera_ensure_speaker_matcher_obj "$VERA_NATIVE_DIR" ""
  vera_ensure_desktop_support_objs "$VERA_NATIVE_DIR"
  vera_ensure_vault_lab_objs "$VERA_NATIVE_DIR" "-DVERA_SPEAKER_VAULT_LAB"
}

if [[ "${ZSH_EVAL_CONTEXT:-}" == "toplevel" ]]; then
  set -euo pipefail
  _self_native_dir="${0:A:h:h}"
  case "${1:-}" in
    --prewarm)
      vera_smoke_cache_prewarm "$_self_native_dir"
      ;;
    --audiocore-dir)
      vera_ensure_audiocore "$_self_native_dir"
      print -r -- "$VERA_AUDIOCORE_DIR"
      ;;
    *)
      print -u2 "Usage: $0 --prewarm | --audiocore-dir"
      exit 64
      ;;
  esac
fi
