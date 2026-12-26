#!/bin/zsh
set -euo pipefail
task_native_dir="${0:A:h:h}"
source "$task_native_dir/scripts/_smoke_cache.sh"
task_fixture_dir="$(mktemp -d "${TMPDIR:-/tmp}/vera-update-install.XXXXXXXX")"
task_server_pid=''
task_stage='compiling the update smoke test'
cleanup() {
  local task_status=$?
  if [[ -n "$task_server_pid" ]]; then
    kill "$task_server_pid" 2>/dev/null || true
    wait "$task_server_pid" 2>/dev/null || true
  fi
  rm -rf -- "$task_fixture_dir"
  if (( task_status != 0 )); then
    print -u2 "Update install smoke failed while $task_stage (exit $task_status)"
  fi
}
trap cleanup EXIT

vera_ensure_desktop_support_objs "$task_native_dir"
dh="$task_native_dir/Sources/DesktopHost"
vera_build_cached_bin "UpdateInstallSmoke" 0 "" "" \
  --objs "$VERA_RELEASE_OBJ" "$VERA_UPDATE_PKG_OBJ" "$VERA_UPDATE_INST_OBJ" \
  --compile "$task_native_dir/scripts/UpdateInstallSmoke.swift" \
  --peers "$dh/VeraRelease.swift" "$dh/VeraUpdatePackage.swift" "$dh/VeraUpdateInstaller.swift"
smoke_bin="$VERA_CACHED_BIN"

task_stage='starting the loopback download fixture'
"${ZSJH_PYTHON:-python3}" "$task_native_dir/scripts/update_download_fixture.py" "$task_fixture_dir" &
task_server_pid=$!
for task_attempt in {1..1000}; do
  [[ -s "$task_fixture_dir/download-server.json" ]] && break
  kill -0 "$task_server_pid"
  sleep 0.02
done
if [[ ! -s "$task_fixture_dir/download-server.json" ]]; then
  print -u2 'Loopback download fixture did not become ready within 20 seconds.'
  exit 1
fi
task_stage='running the update smoke test'
# Match Finder launches that have no locale variables.
/usr/bin/env -u LANG -u LC_ALL -u LC_CTYPE "$smoke_bin" "$task_fixture_dir"
