#!/bin/zsh
set -euo pipefail
native_dir="${0:A:h:h}"
source "$native_dir/scripts/_smoke_cache.sh"
vera_ensure_audiocore "$native_dir"

vera_build_cached_bin "CloudASRSmoke" 1 "" "" \
  --compile "$native_dir/scripts/CloudASRSmoke.swift"
"$VERA_CACHED_BIN"
