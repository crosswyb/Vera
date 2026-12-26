#!/bin/zsh
set -euo pipefail
task_native_dir="${0:A:h:h}"
source "$task_native_dir/scripts/_smoke_cache.sh"
vera_ensure_audiocore "$task_native_dir"
vera_ensure_speaker_vault_obj "$task_native_dir"
vera_ensure_speaker_matcher_obj "$task_native_dir" ""
vera_ensure_desktop_support_objs "$task_native_dir"

dh="$task_native_dir/Sources/DesktopHost"
vera_ensure_obj "SpeakerLocalCoordinator" 1 "" \
  "$dh/SpeakerLocalCoordinator.swift" \
  "$dh/SpeakerVault.swift" \
  "$dh/SpeakerMatcher.swift"
coord_obj="$VERA_LAST_OBJ"

task_fixture_dir="$(mktemp -d "${TMPDIR:-/tmp}/vera-capture-finish.XXXXXXXX")"
trap 'rm -rf -- "$task_fixture_dir"' EXIT
"${ZSJH_PYTHON:-python3}" - "$task_native_dir" "$task_fixture_dir" <<'PY'
from pathlib import Path
import sys

native, fixture = map(Path, sys.argv[1:])
source = (native / 'Sources/DesktopHost/DesktopHost.swift').read_text()
marker = '\n@main\nstruct DesktopHostMain {'
assert source.count(marker) == 1, 'Cannot isolate DesktopHost entry point'
source = source.split(marker)[0].replace('import AudioCore\n', '')
helper = (native / 'Sources/AudioHelper/AudioHelper.swift').read_text()
assert helper.count('struct AudioHelperMain {') == 1
helper = helper.split('@main')[0].replace('import AudioCore', '')
assert helper.count('let core = AudioCore()') == 1 and helper.count('includedProcessID: command.processID,') == 1
helper = helper.replace('let core = AudioCore()', 'let core = AudioCore(makeSource: { _, _ in fixtureHelperSource })')
helper = helper.replace('includedProcessID: command.processID,', 'transcribe: false, includedProcessID: command.processID,')
source += chr(10) + helper
(fixture / 'CaptureFinishFixture.swift').write_text(
    '@testable import AudioCore\n' + source + '\n' + (native / 'scripts/CaptureFinishSmoke.swift').read_text())
PY

vera_build_cached_bin "CaptureFinishSmoke" 1 "" "" \
  --objs "$VERA_RELEASE_OBJ" "$VERA_UPDATE_PKG_OBJ" "$VERA_UPDATE_INST_OBJ" \
         "$VERA_ORIG_STAGE_OBJ" "$VERA_SPEAKER_VAULT_OBJ" "$VERA_SPEAKER_MATCHER_OBJ" "$coord_obj" \
  --compile "$task_fixture_dir/CaptureFinishFixture.swift" \
  --peers "$dh/VeraRelease.swift" "$dh/VeraUpdatePackage.swift" "$dh/VeraUpdateInstaller.swift" \
          "$dh/OriginalSaveStaging.swift" "$dh/SpeakerVault.swift" "$dh/SpeakerMatcher.swift" \
          "$dh/SpeakerLocalCoordinator.swift"

VERA_WORKBENCH_STATE_DIR="$task_fixture_dir/state" VERA_WORKBENCH_OUTPUT_ROOT="$task_fixture_dir/output" \
  "$VERA_CACHED_BIN" "$@"
