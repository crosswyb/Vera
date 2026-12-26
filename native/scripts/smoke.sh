#!/bin/zsh
set -euo pipefail
task_native_dir="${0:A:h:h}"
swift build --package-path "$task_native_dir"
task_bin_dir="$(swift build --package-path "$task_native_dir" --show-bin-path)"
mkdir -p "$task_native_dir/build"
if [[ -f "$task_bin_dir/libAudioCore.a" || -f "$task_bin_dir/libAudioCore.dylib" ]]; then
  task_link_inputs=(-L "$task_bin_dir" -lAudioCore)
else
  # The native SwiftPM build system leaves automatic libraries as object files.
  task_link_inputs=("$task_bin_dir"/AudioCore.build/*.swift.o(N))
  if (( ${#task_link_inputs} == 0 )); then
    print -u2 "AudioCore build products are missing from $task_bin_dir"
    exit 1
  fi
fi
swiftc -parse-as-library -swift-version 5 -I "$task_bin_dir" -I "$task_bin_dir/Modules" "${task_link_inputs[@]}" \
  "$task_native_dir/scripts/CoreSmoke.swift" -o "$task_native_dir/build/AudioCoreSmoke"
"$task_native_dir/build/AudioCoreSmoke"
swiftc -parse-as-library -swift-version 5 -I "$task_bin_dir" -I "$task_bin_dir/Modules" "${task_link_inputs[@]}" \
  "$task_native_dir/scripts/NativePerfR2Smoke.swift" -o "$task_native_dir/build/NativePerfR2Smoke"
"$task_native_dir/build/NativePerfR2Smoke"
swiftc -parse-as-library -swift-version 5 "$task_native_dir/Sources/AudioCore/AudioEvent.swift" \
  "$task_native_dir/Sources/AudioCore/CaptureRecording.swift" "$task_native_dir/scripts/RecordingSmoke.swift" \
  -o "$task_native_dir/build/RecordingSmoke"
"$task_native_dir/build/RecordingSmoke"
swiftc -parse-as-library -swift-version 5 "$task_native_dir/Sources/AudioCore/VaultNavigation.swift" \
  "$task_native_dir/scripts/VaultNavigationSmoke.swift" \
  -o "$task_native_dir/build/VaultNavigationSmoke"
"$task_native_dir/build/VaultNavigationSmoke"

# Offline synthetic smoke for speaker-memory vault, peer channel, and opt-in consent boundaries.
/bin/zsh "$task_native_dir/scripts/test-speaker-native.sh"
