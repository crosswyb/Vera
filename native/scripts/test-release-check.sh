#!/bin/zsh
set -euo pipefail
task_native_dir="${0:A:h:h}"
source "$task_native_dir/scripts/_smoke_cache.sh"
task_fixture_dir="$(mktemp -d "${TMPDIR:-/tmp}/vera-release-check.XXXXXXXX")"
trap 'rm -rf -- "$task_fixture_dir"' EXIT
smoke_bin=""
vera_smoke_compile "$task_native_dir" "ReleaseCheckSmoke" \
  "$task_fixture_dir/ReleaseCheckSmoke" smoke_bin -- \
  -parse-as-library -swift-version 5 -- \
  "$task_native_dir/Sources/DesktopHost/VeraRelease.swift" \
  "$task_native_dir/Sources/DesktopHost/VeraUpdatePackage.swift" \
  "$task_native_dir/scripts/ReleaseCheckSmoke.swift"
"$smoke_bin" "$@"
