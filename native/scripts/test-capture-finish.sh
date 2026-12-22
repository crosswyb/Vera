#!/bin/zsh
set -euo pipefail
task_native_dir="${0:A:h:h}"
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
    source + '\n' + (native / 'scripts/CaptureFinishSmoke.swift').read_text())
PY
swiftc -parse-as-library -swift-version 5 -target arm64-apple-macos26.0 \
  "$task_native_dir"/Sources/AudioCore/*.swift "$task_native_dir/Sources/DesktopHost/VeraRelease.swift" \
  "$task_native_dir/Sources/DesktopHost/VeraUpdatePackage.swift" "$task_native_dir/Sources/DesktopHost/VeraUpdateInstaller.swift" \
  "$task_native_dir/Sources/DesktopHost/OriginalSaveStaging.swift" \
  "$task_native_dir/Sources/DesktopHost/SpeakerVault.swift" \
  "$task_native_dir/Sources/DesktopHost/SpeakerMatcher.swift" \
  "$task_native_dir/Sources/DesktopHost/SpeakerLocalCoordinator.swift" \
  "$task_fixture_dir/CaptureFinishFixture.swift" \
  -o "$task_fixture_dir/CaptureFinishSmoke"
VERA_WORKBENCH_STATE_DIR="$task_fixture_dir/state" VERA_WORKBENCH_OUTPUT_ROOT="$task_fixture_dir/output" \
  "$task_fixture_dir/CaptureFinishSmoke" "$@"
