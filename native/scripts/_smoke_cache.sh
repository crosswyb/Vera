# Shared content-addressed smoke binary cache for native/scripts/test-*.sh.
#
# Environment controls:
#   VERA_NO_SMOKE_CACHE=1      Bypass cache read/write and compile directly to fallback path.
#   VERA_SMOKE_CACHE_DIR=...   Override cache root (default: <native_dir>/build/smoke-cache).
#   VERA_SKIP_SWIFTPM_BUILD=1  Skip `swift build --target AudioCore` on AudioCore-linked cache miss.

typeset -g _VERA_SWIFTC_VERSION=""

_vera_smoke_swiftc_version() {
  if [[ -z "${_VERA_SWIFTC_VERSION:-}" ]]; then
    _VERA_SWIFTC_VERSION="$(swiftc --version 2>&1)"
  fi
}

_vera_smoke_split_args() {
  local flags_var="$1"
  local files_var="$2"
  shift 2
  if [[ "${1:-}" != "--" ]]; then
    print -u2 "vera_smoke_compile: expected '--' before swiftc flags"
    return 64
  fi
  shift
  local -a parsed_flags=()
  while (( $# > 0 )) && [[ "$1" != "--" ]]; do
    parsed_flags+=("$1")
    shift
  done
  if [[ "${1:-}" != "--" ]]; then
    print -u2 "vera_smoke_compile: expected second '--' before input files"
    return 64
  fi
  shift
  local -a parsed_files=("$@")
  if (( ${#parsed_files} == 0 )); then
    print -u2 "vera_smoke_compile: expected at least one input Swift file"
    return 64
  fi
  set -A "$flags_var" "${parsed_flags[@]}"
  set -A "$files_var" "${parsed_files[@]}"
}

_vera_smoke_cache_key() {
  local native_dir="$1"
  local kind="$2"
  local binary_name="$3"
  local flags_var="$4"
  local files_var="$5"
  local out_key_var="$6"
  local -a flags=("${(@P)flags_var}")
  local -a files=("${(@P)files_var}")

  _vera_smoke_swiftc_version
  local digest
  digest="$({
    print -r -- "vera-smoke-cache-v1|${kind}|${binary_name}"
    print -r -- "$_VERA_SWIFTC_VERSION"
    print -r -- "--flags--"
    local item
    for item in "${flags[@]}"; do
      print -r -- "$item"
    done
    print -r -- "--files--"
    for item in "${files[@]}"; do
      print -r -- "${item#$native_dir/}"
    done
    print -r -- "--sha256--"
    shasum -a 256 -- "${files[@]}" | awk '{print $1}'
  } | shasum -a 256 | awk '{print $1}')"
  : ${(P)out_key_var::=$digest}
}

# Usage:
#   vera_smoke_compile <native_dir> <binary_name> <fallback_out> <out_var> -- <swiftc_flags...> -- <input_files...>
vera_smoke_compile() {
  local native_dir="$1"
  local binary_name="$2"
  local fallback_out="$3"
  local out_var="$4"
  shift 4

  local -a flags=()
  local -a files=()
  _vera_smoke_split_args flags files "$@"

  if [[ "${VERA_NO_SMOKE_CACHE:-0}" == "1" ]]; then
    swiftc "${flags[@]}" "${files[@]}" -o "$fallback_out"
    : ${(P)out_var::=$fallback_out}
    return 0
  fi

  local key_hash=""
  _vera_smoke_cache_key "$native_dir" "raw" "$binary_name" flags files key_hash

  local cache_dir="${VERA_SMOKE_CACHE_DIR:-$native_dir/build/smoke-cache}"
  local cache_bin="$cache_dir/${binary_name}-${key_hash:0:32}"
  if [[ -x "$cache_bin" ]]; then
    : ${(P)out_var::=$cache_bin}
    return 0
  fi

  mkdir -p "$cache_dir"
  local tmp_bin
  tmp_bin="$(mktemp "$cache_dir/.${binary_name}.tmp.XXXXXXXX")"
  if ! swiftc "${flags[@]}" "${files[@]}" -o "$tmp_bin"; then
    rm -f -- "$tmp_bin"
    return 1
  fi
  mv -f -- "$tmp_bin" "$cache_bin"
  : ${(P)out_var::=$cache_bin}
}

# Usage:
#   vera_smoke_compile_audiocore <native_dir> <binary_name> <fallback_out> <out_var> -- <swiftc_flags...> -- <smoke_files...>
vera_smoke_compile_audiocore() {
  local native_dir="$1"
  local binary_name="$2"
  local fallback_out="$3"
  local out_var="$4"
  shift 4

  local -a flags=()
  local -a smoke_files=()
  _vera_smoke_split_args flags smoke_files "$@"

  local cache_dir="${VERA_SMOKE_CACHE_DIR:-$native_dir/build/smoke-cache}"
  local cache_bin=""
  if [[ "${VERA_NO_SMOKE_CACHE:-0}" != "1" ]]; then
    local -a key_files=("$native_dir/Package.swift" "$native_dir"/Sources/AudioCore/*.swift "${smoke_files[@]}")
    local key_hash=""
    _vera_smoke_cache_key "$native_dir" "audiocore" "$binary_name" flags key_files key_hash
    cache_bin="$cache_dir/${binary_name}-${key_hash:0:32}"
    if [[ -x "$cache_bin" ]]; then
      : ${(P)out_var::=$cache_bin}
      return 0
    fi
  fi

  if [[ "${VERA_SKIP_SWIFTPM_BUILD:-0}" != "1" ]]; then
    swift build --package-path "$native_dir" --target AudioCore >/dev/null
  fi
  local bin_dir
  bin_dir="$(swift build --package-path "$native_dir" --show-bin-path)"
  local -a audio_link_inputs=()
  if [[ -f "$bin_dir/libAudioCore.a" || -f "$bin_dir/libAudioCore.dylib" ]]; then
    audio_link_inputs=(-L "$bin_dir" -lAudioCore)
  elif [[ -f "$bin_dir/AudioCore.o" ]]; then
    audio_link_inputs=("$bin_dir/AudioCore.o")
  else
    audio_link_inputs=("$bin_dir"/AudioCore.build/*.swift.o(N))
    if (( ${#audio_link_inputs} == 0 )); then
      print -u2 "AudioCore build products are missing from $bin_dir"
      return 1
    fi
  fi

  if [[ "${VERA_NO_SMOKE_CACHE:-0}" == "1" ]]; then
    swiftc "${flags[@]}" -I "$bin_dir" -I "$bin_dir/Modules" "${audio_link_inputs[@]}" \
      "${smoke_files[@]}" -o "$fallback_out"
    : ${(P)out_var::=$fallback_out}
    return 0
  fi

  mkdir -p "$cache_dir"
  local tmp_bin
  tmp_bin="$(mktemp "$cache_dir/.${binary_name}.tmp.XXXXXXXX")"
  if ! swiftc "${flags[@]}" -I "$bin_dir" -I "$bin_dir/Modules" "${audio_link_inputs[@]}" \
    "${smoke_files[@]}" -o "$tmp_bin"; then
    rm -f -- "$tmp_bin"
    return 1
  fi
  mv -f -- "$tmp_bin" "$cache_bin"
  : ${(P)out_var::=$cache_bin}
}
