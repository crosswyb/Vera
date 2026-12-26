#!/bin/zsh
set -euo pipefail
task_native_dir="${0:A:h:h}"
source "$task_native_dir/scripts/_smoke_cache.sh"
vera_ensure_desktop_support_objs "$task_native_dir"
dh="$task_native_dir/Sources/DesktopHost"

vera_build_cached_bin "ReleaseCheckSmoke" 0 "" "" \
  --objs "$VERA_RELEASE_OBJ" "$VERA_UPDATE_PKG_OBJ" \
  --compile "$task_native_dir/scripts/ReleaseCheckSmoke.swift" \
  --peers "$dh/VeraRelease.swift" "$dh/VeraUpdatePackage.swift"
"$VERA_CACHED_BIN" "$@"
