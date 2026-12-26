#!/bin/zsh
# Content-addressed build cache for native Swift smoke scripts under native/build/smoke-cache.
# Safe to source from native/scripts/test-*.sh OR invoke directly with `--prewarm` / `--audiocore-dir`.
# VERA_NO_SMOKE_CACHE=1 gives the script a clean private build tree, including
# any SwiftPM lab builds. Keep it alive until all child smokes have finished.
typeset -g _vera_temporary_cache=""
_vera_remove_temporary_cache() {
  [[ -z "$_vera_temporary_cache" ]] || rm -rf -- "$_vera_temporary_cache"
}

_vera_cache_die() {
  print -u2 -- "_smoke_cache: $*"
  exit 1
}

vera_smoke_cache_init() {
  local native_dir="$1"
  VERA_NATIVE_DIR="${native_dir:A}"
  if [[ "${VERA_NO_SMOKE_CACHE:-0}" == 1 && -z "$_vera_temporary_cache" ]]; then
    _vera_temporary_cache="$(mktemp -d "${TMPDIR:-/tmp}/vera-smoke-build.XXXXXXXX")"
    VERA_SMOKE_CACHE_DIR="$_vera_temporary_cache"
    zshexit_functions+=(_vera_remove_temporary_cache)
  fi
  VERA_SMOKE_CACHE_DIR="${VERA_SMOKE_CACHE_DIR:-$VERA_NATIVE_DIR/build/smoke-cache}"
  mkdir -p "$VERA_SMOKE_CACHE_DIR/bin" "$VERA_SMOKE_CACHE_DIR/obj" "$VERA_SMOKE_CACHE_DIR/locks"
  if [[ -z "${VERA_SDK_PATH:-}" ]]; then
    VERA_SDK_PATH="$(xcrun --show-sdk-path)"
  fi
  if [[ -z "${VERA_SWIFTC_VER:-}" ]]; then
    VERA_SWIFTC_VER="$(swiftc --version 2>&1 | head -n 2 | tr '\n' ' ')"
  fi
  if [[ -z "${_vera_cache_version:-}" ]]; then
    _vera_cache_version="$(xcrun --show-sdk-build-version)|$(/usr/bin/shasum -a 256 "$VERA_NATIVE_DIR/scripts/_smoke_cache.sh" | awk '{print $1}')"
  fi
  if [[ -z "${VERA_SMOKE_JOBS:-}" ]]; then
    local _ncpu
    _ncpu="$(sysctl -n hw.logicalcpu 2>/dev/null || echo 3)"
    if (( _ncpu > 4 )); then
      VERA_SMOKE_JOBS=4
    elif (( _ncpu < 1 )); then
      VERA_SMOKE_JOBS=1
    else
      VERA_SMOKE_JOBS="$_ncpu"
    fi
  fi
  [[ "$VERA_SMOKE_JOBS" == <1-> ]] || _vera_cache_die "VERA_SMOKE_JOBS must be a positive integer"
}

_vera_cache_hash() {
  local tag="$1"
  local extra="$2"
  shift 2
  {
    print -r -- "v2|${_vera_cache_version}|${VERA_SWIFTC_VER}|${tag}|${extra}"
    if (( $# > 0 )); then
      local input
      for input in "$@"; do
        # Generated fixtures move with mktemp, but their basename stays fixed.
        if [[ "$input" == "$VERA_NATIVE_DIR/"* ]]; then
          print -r -- "${input#$VERA_NATIVE_DIR/}"
        else
          print -r -- "${input:t}"
        fi
      done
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
      _vera_cache_die "Timed out waiting for smoke build lock: ${1}"
    fi
  done
  print -r -- "$$" > "$lock_dir/pid" 2>/dev/null || true
}

_vera_cache_unlock() {
  local lock_dir="$VERA_SMOKE_CACHE_DIR/locks/${1}.lock"
  rm -rf -- "$lock_dir" 2>/dev/null || true
}

# A caller that just built AudioCore with SwiftPM can reuse that exact module.
# Key objects and binaries by the actual build products, never by the source
# hash of the separate, prewarmed dylib.
_vera_use_swiftpm_audiocore() {
  local bin_dir="$VERA_NATIVE_DIR/.build/debug"
  # SwiftPM's Swift Build backend stores per-architecture modules under
  # AudioCore.swiftmodule/. Its older backend emits a single file in Modules/.
  local -a modules=("$bin_dir"/AudioCore.swiftmodule/*.swiftmodule(N)) products=()
  local include_dir="$bin_dir"
  # A product-only build refreshes AudioCore.o but may leave a stale archive
  # from a prior full build. Match the object layout to the selected module.
  if [[ -f "$bin_dir/Modules/AudioCore.swiftmodule" ]]; then
    (( ${#modules} == 0 )) || return 1  # Mixed backends: use our isolated module.
    include_dir="$bin_dir/Modules"
    modules=("$include_dir/AudioCore.swiftmodule")
    products=("$bin_dir"/AudioCore.build/*.swift.o(N))
  elif (( ${#modules} > 0 )); then
    products=("$bin_dir"/AudioCore.o(N))
  elif [[ -f "$bin_dir/AudioCore.swiftmodule" ]]; then
    modules=("$bin_dir/AudioCore.swiftmodule")
  else
    return 1
  fi
  if (( ${#products} == 0 )); then
    local library module
    for library in "$bin_dir/libAudioCore.a" "$bin_dir/libAudioCore.dylib"; do
      [[ -f "$library" ]] || continue
      for module in "${modules[@]}"; do
        [[ "$library" -ot "$module" ]] && continue 2
      done
      products=("$library")
      break
    done
  fi
  (( ${#products} > 0 )) || return 1
  VERA_AUDIOCORE_KEY="$(_vera_cache_hash "audiocore-swiftpm" "$bin_dir" "${modules[@]}" "${products[@]}")" || return 1
  VERA_AUDIOCORE_DIR="$bin_dir"
  VERA_AUDIOCORE_INCLUDE_FLAGS=(-I "$include_dir")
  VERA_AUDIOCORE_LINK_FLAGS=("${products[@]}" -Xlinker -rpath -Xlinker "$bin_dir")
}

# Build or reuse libAudioCore.dylib + AudioCore.swiftmodule (with -enable-testing for @testable import AudioCore).
vera_ensure_audiocore() {
  local native_dir="$1"
  vera_smoke_cache_init "$native_dir"
  if [[ "${VERA_SKIP_SWIFTPM_BUILD:-0}" == 1 ]] && _vera_use_swiftpm_audiocore; then
    return 0
  fi
  local -a audio_sources
  audio_sources=("$VERA_NATIVE_DIR"/Sources/AudioCore/*.swift(N))
  (( ${#audio_sources} > 0 )) || _vera_cache_die "No Sources/AudioCore/*.swift found"
  local ac_flags="-parse-as-library -swift-version 5 -enable-testing -D DEBUG -target arm64-apple-macos26.0"
  local ac_key
  ac_key="$(_vera_cache_hash "audiocore" "$ac_flags" "${audio_sources[@]}")"
  local target_dir="$VERA_SMOKE_CACHE_DIR/audiocore-${ac_key}"

  if [[ ! -f "$target_dir/libAudioCore.dylib" || ! -f "$target_dir/AudioCore.swiftmodule" ]]; then
    _vera_cache_lock "audiocore-${ac_key}"
    if [[ ! -f "$target_dir/libAudioCore.dylib" || ! -f "$target_dir/AudioCore.swiftmodule" ]]; then
      local tmp_dir="$VERA_SMOKE_CACHE_DIR/.tmp-audiocore-${ac_key}-$$-${RANDOM}"
      mkdir -p "$tmp_dir"
      if ! swiftc -parse-as-library -swift-version 5 -enable-testing -D DEBUG -target arm64-apple-macos26.0 \
        -j "$VERA_SMOKE_JOBS" -num-threads "$VERA_SMOKE_JOBS" \
        -emit-module -emit-library -module-name AudioCore \
        -Xlinker -install_name -Xlinker @rpath/libAudioCore.dylib \
        -o "$tmp_dir/libAudioCore.dylib" \
        -emit-module-path "$tmp_dir/AudioCore.swiftmodule" \
        "${audio_sources[@]}"; then
        rm -rf -- "$tmp_dir"
        _vera_cache_unlock "audiocore-${ac_key}"
        return 1
      fi
      # An interrupted cache restore can leave just one of the two files.
      # Only this lock owner publishes an AudioCore directory.
      [[ ! -d "$target_dir" ]] || rm -rf -- "$target_dir"
      mv "$tmp_dir" "$target_dir"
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
  # Compile missing lab objects in parallel (bounded to VERA_SMOKE_JOBS), then resolve paths cleanly.
  local -a pids=()
  local -a alive=()
  local failed=0
  local -a targets=(
    "SpeakerVault"
    "SpeakerPinnedModelLab"
    "SpeakerVaultLabBridge"
    "SpeakerSealedTrackAudio"
    "SpeakerSelectedEmbeddingLab"
  )
  local t p
  for t in "${targets[@]}"; do
    while (( ${#pids} >= VERA_SMOKE_JOBS )); do
      alive=()
      for p in "${pids[@]}"; do
        if kill -0 "$p" 2>/dev/null; then
          alive+=("$p")
        else
          wait "$p" || failed=1
        fi
      done
      pids=("${alive[@]}")
      (( ${#pids} >= VERA_SMOKE_JOBS )) && sleep 0.05
    done
    case "$t" in
      SpeakerVault)
        ( vera_ensure_speaker_vault_obj "$native_dir" ) &
        ;;
      SpeakerPinnedModelLab)
        ( vera_ensure_obj "SpeakerPinnedModelLab" 0 "$flags_str" "$ac/SpeakerPinnedModelLab.swift" \
            "$dh/SpeakerVault.swift" "$dh/SpeakerVaultLabBridge.swift" "$dh/SpeakerSealedTrackAudio.swift" "$dh/SpeakerSelectedEmbeddingLab.swift" ) &
        ;;
      SpeakerVaultLabBridge)
        ( vera_ensure_obj "SpeakerVaultLabBridge" 0 "$flags_str" "$dh/SpeakerVaultLabBridge.swift" \
            "$ac/SpeakerPinnedModelLab.swift" "$dh/SpeakerVault.swift" "$dh/SpeakerSealedTrackAudio.swift" "$dh/SpeakerSelectedEmbeddingLab.swift" ) &
        ;;
      SpeakerSealedTrackAudio)
        ( vera_ensure_obj "SpeakerSealedTrackAudio" 0 "$flags_str" "$dh/SpeakerSealedTrackAudio.swift" \
            "$ac/SpeakerPinnedModelLab.swift" "$dh/SpeakerVault.swift" "$dh/SpeakerVaultLabBridge.swift" "$dh/SpeakerSelectedEmbeddingLab.swift" ) &
        ;;
      SpeakerSelectedEmbeddingLab)
        ( vera_ensure_obj "SpeakerSelectedEmbeddingLab" 0 "$flags_str" "$dh/SpeakerSelectedEmbeddingLab.swift" \
            "$ac/SpeakerPinnedModelLab.swift" "$dh/SpeakerVault.swift" "$dh/SpeakerVaultLabBridge.swift" "$dh/SpeakerSealedTrackAudio.swift" ) &
        ;;
    esac
    pids+=($!)
  done
  for p in "${pids[@]}"; do
    wait "$p" || failed=1
  done
  (( failed == 0 )) || return 1

  # All 5 objects now exist on disk; resolve exported paths via instant cache hits.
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
          -j "$VERA_SMOKE_JOBS" "${ac_inc[@]}" "${extra_flags[@]}" "${compile_files[@]}" "${ac_link[@]}" -o "$tmp_bin"; then
          rm -rf -- "$tmp_dir"
          _vera_cache_unlock "bin-${bin_name}-${bin_key}"
          return 1
        fi
      else
        local -a part_objs=()
        local -a part_pids=()
        local -a alive=()
        local -a all_peers=()
        local part_failed=0
        local idx=0
        local f other p part_o
        for f in "${compile_files[@]}"; do
          idx=$(( idx + 1 ))
          part_o="$tmp_dir/part_${idx}.o"
          part_objs+=("$part_o")
          all_peers=("${peer_files[@]}")
          for other in "${compile_files[@]}"; do
            [[ "$other" == "$f" ]] || all_peers+=("$other")
          done
          if (( ${#compile_files} == 1 )); then
            if ! swiftc -frontend -c -parse-as-library -swift-version 5 \
              -sdk "$VERA_SDK_PATH" -target arm64-apple-macos26.0 -module-name SmokeMain \
              "${ac_inc[@]}" "${extra_flags[@]}" \
              -primary-file "$f" "${all_peers[@]}" -o "$part_o"; then
              part_failed=1
              break
            fi
          else
            while (( ${#part_pids} >= VERA_SMOKE_JOBS )); do
              alive=()
              for p in "${part_pids[@]}"; do
                if kill -0 "$p" 2>/dev/null; then
                  alive+=("$p")
                else
                  wait "$p" || part_failed=1
                fi
              done
              part_pids=("${alive[@]}")
              (( ${#part_pids} >= VERA_SMOKE_JOBS )) && sleep 0.05
            done
            (
              swiftc -frontend -c -parse-as-library -swift-version 5 \
                -sdk "$VERA_SDK_PATH" -target arm64-apple-macos26.0 -module-name SmokeMain \
                "${ac_inc[@]}" "${extra_flags[@]}" \
                -primary-file "$f" "${all_peers[@]}" -o "$part_o"
            ) &
            part_pids+=($!)
          fi
        done
        for p in "${part_pids[@]}"; do
          wait "$p" || part_failed=1
        done
        if (( part_failed != 0 )); then
          rm -rf -- "$tmp_dir"
          _vera_cache_unlock "bin-${bin_name}-${bin_key}"
          return 1
        fi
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

_vera_prewarm_one_obj() {
  local target="$1"
  local dh="$VERA_NATIVE_DIR/Sources/DesktopHost"
  local ac="$VERA_NATIVE_DIR/Sources/AudioCore"
  local lab_flags="-DVERA_SPEAKER_VAULT_LAB"
  case "$target" in
    SpeakerVault)
      vera_ensure_obj "SpeakerVault" 0 "" "$dh/SpeakerVault.swift"
      ;;
    SpeakerMatcher)
      vera_ensure_obj "SpeakerMatcher" 0 "" "$dh/SpeakerMatcher.swift" "$dh/SpeakerVault.swift"
      ;;
    VeraRelease)
      vera_ensure_obj "VeraRelease" 0 "" "$dh/VeraRelease.swift" "$dh/VeraUpdatePackage.swift"
      ;;
    VeraUpdatePackage)
      vera_ensure_obj "VeraUpdatePackage" 0 "" "$dh/VeraUpdatePackage.swift" "$dh/VeraRelease.swift"
      ;;
    VeraUpdateInstaller)
      vera_ensure_obj "VeraUpdateInstaller" 0 "" "$dh/VeraUpdateInstaller.swift" "$dh/VeraRelease.swift" "$dh/VeraUpdatePackage.swift"
      ;;
    OriginalSaveStaging)
      vera_ensure_obj "OriginalSaveStaging" 0 "" "$dh/OriginalSaveStaging.swift"
      ;;
    SpeakerPinnedModelLab)
      vera_ensure_obj "SpeakerPinnedModelLab" 0 "$lab_flags" "$ac/SpeakerPinnedModelLab.swift" \
        "$dh/SpeakerVault.swift" "$dh/SpeakerVaultLabBridge.swift" "$dh/SpeakerSealedTrackAudio.swift" "$dh/SpeakerSelectedEmbeddingLab.swift"
      ;;
    SpeakerVaultLabBridge)
      vera_ensure_obj "SpeakerVaultLabBridge" 0 "$lab_flags" "$dh/SpeakerVaultLabBridge.swift" \
        "$ac/SpeakerPinnedModelLab.swift" "$dh/SpeakerVault.swift" "$dh/SpeakerSealedTrackAudio.swift" "$dh/SpeakerSelectedEmbeddingLab.swift"
      ;;
    SpeakerSealedTrackAudio)
      vera_ensure_obj "SpeakerSealedTrackAudio" 0 "$lab_flags" "$dh/SpeakerSealedTrackAudio.swift" \
        "$ac/SpeakerPinnedModelLab.swift" "$dh/SpeakerVault.swift" "$dh/SpeakerVaultLabBridge.swift" "$dh/SpeakerSelectedEmbeddingLab.swift"
      ;;
    SpeakerSelectedEmbeddingLab)
      vera_ensure_obj "SpeakerSelectedEmbeddingLab" 0 "$lab_flags" "$dh/SpeakerSelectedEmbeddingLab.swift" \
        "$ac/SpeakerPinnedModelLab.swift" "$dh/SpeakerVault.swift" "$dh/SpeakerVaultLabBridge.swift" "$dh/SpeakerSealedTrackAudio.swift"
      ;;
    SpeakerLocalCoordinator)
      vera_ensure_obj "SpeakerLocalCoordinator" 1 "" \
        "$dh/SpeakerLocalCoordinator.swift" "$dh/SpeakerVault.swift" "$dh/SpeakerMatcher.swift"
      ;;
    *)
      _vera_cache_die "Unknown prewarm target: $target"
      ;;
  esac
}

vera_smoke_cache_prewarm() {
  local native_dir="$1"
  vera_smoke_cache_init "$native_dir"
  # Step 1: Compile AudioCore dylib/swiftmodule across VERA_SMOKE_JOBS threads.
  vera_ensure_audiocore "$VERA_NATIVE_DIR"

  # Step 2: Compile all 11 shared support objects in parallel (bounded to VERA_SMOKE_JOBS).
  # Ordered heaviest-first so long objects (SpeakerLocalCoordinator, SpeakerVault) start immediately.
  local -a obj_targets=(
    "SpeakerLocalCoordinator"
    "SpeakerVault"
    "SpeakerMatcher"
    "SpeakerVaultLabBridge"
    "SpeakerSelectedEmbeddingLab"
    "SpeakerSealedTrackAudio"
    "VeraUpdatePackage"
    "VeraRelease"
    "VeraUpdateInstaller"
    "OriginalSaveStaging"
    "SpeakerPinnedModelLab"
  )
  local -a pids=()
  local -a alive=()
  local failed=0
  local target p
  for target in "${obj_targets[@]}"; do
    while (( ${#pids} >= VERA_SMOKE_JOBS )); do
      alive=()
      for p in "${pids[@]}"; do
        if kill -0 "$p" 2>/dev/null; then
          alive+=("$p")
        else
          wait "$p" || failed=1
        fi
      done
      pids=("${alive[@]}")
      (( ${#pids} >= VERA_SMOKE_JOBS )) && sleep 0.05
    done
    ( _vera_prewarm_one_obj "$target" ) &
    pids+=($!)
  done
  for p in "${pids[@]}"; do
    wait "$p" || failed=1
  done
  return "$failed"
}

if [[ "${ZSH_EVAL_CONTEXT:-}" == "toplevel" ]]; then
  set -euo pipefail
  _self_native_dir="${0:A:h:h}"
  case "${1:-}" in
    --prewarm)
      vera_smoke_cache_prewarm "$_self_native_dir"
      ;;
    --audiocore-dir)
      # The Python caller needs a standalone dylib and swiftmodule.
      VERA_SKIP_SWIFTPM_BUILD=0 VERA_NO_SMOKE_CACHE=0 vera_ensure_audiocore "$_self_native_dir"
      print -r -- "$VERA_AUDIOCORE_DIR"
      ;;
    *)
      print -u2 "Usage: $0 --prewarm | --audiocore-dir"
      exit 64
      ;;
  esac
fi
