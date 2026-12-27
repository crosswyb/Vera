#!/bin/zsh
set -euo pipefail
task_native_dir="${0:A:h:h}"
source "$task_native_dir/scripts/_smoke_cache.sh"
/bin/zsh "$task_native_dir/scripts/test-smoke-products.sh"
vera_ensure_audiocore "$task_native_dir"

vera_build_cached_bin "AudioCoreSmoke" 1 "" "" \
  --compile "$task_native_dir/scripts/CoreSmoke.swift"
"$VERA_CACHED_BIN"

vera_build_cached_bin "NativePerfR2Smoke" 1 "" "" \
  --compile "$task_native_dir/scripts/NativePerfR2Smoke.swift"
"$VERA_CACHED_BIN"

vera_build_cached_bin "NativePerfR4QwenMLXSmoke" 1 "" "" \
  --compile "$task_native_dir/scripts/NativePerfR4QwenMLXSmoke.swift"
"$VERA_CACHED_BIN"

vera_build_cached_bin "NativePerfR7QwenBatchSmoke" 1 "" "" \
  --compile "$task_native_dir/scripts/NativePerfR7QwenBatchSmoke.swift"
"$VERA_CACHED_BIN"

vera_build_cached_bin "NativePerfR4SpeakerSmoke" 1 "" "" \
  --compile "$task_native_dir/scripts/NativePerfR4SpeakerSmoke.swift"
"$VERA_CACHED_BIN"

vera_build_cached_bin "NativePerfR5CloudSSESmoke" 1 "" "" \
  --compile "$task_native_dir/scripts/NativePerfR5CloudSSESmoke.swift"
"$VERA_CACHED_BIN"

vera_build_cached_bin "NativePerfR5SpeakerParallelMmapSmoke" 1 "" "" \
  --compile "$task_native_dir/scripts/NativePerfR5SpeakerParallelMmapSmoke.swift" \
            "$task_native_dir/Sources/SpeakerWorker/ProductionEngine.swift"
"$VERA_CACHED_BIN"

vera_build_cached_bin "NativePerfR7LSEENDSmoke" 1 "" "" \
  --compile "$task_native_dir/scripts/NativePerfR7LSEENDSmoke.swift" \
            "$task_native_dir/Sources/SpeakerWorker/ProductionEngine.swift"
"$VERA_CACHED_BIN"

vera_build_cached_bin "NativePerfR3AudioQwenSmoke" 1 "" "" \
  --compile "$task_native_dir/scripts/NativePerfR3AudioQwenSmoke.swift" \
            "$task_native_dir/QwenASR/Sources/ZSJHQwenASR/QwenBPETokenizer.swift" \
            "$task_native_dir/QwenASR/Sources/ZSJHQwenASR/AudioLoader.swift"
"$VERA_CACHED_BIN"

vera_build_cached_bin "NativePerfR3SpeakerCoordinatorSmoke" 1 "" "" \
  --compile "$task_native_dir/scripts/NativePerfR3SpeakerCoordinatorSmoke.swift"
"$VERA_CACHED_BIN"

vera_build_cached_bin "NativePerfR6CaptureQwenSmoke" 1 "" "" \
  --compile "$task_native_dir/scripts/NativePerfR6CaptureQwenSmoke.swift" \
            "$task_native_dir/QwenASR/Sources/ZSJHQwenASR/QwenBPETokenizer.swift" \
            "$task_native_dir/QwenASR/Sources/ZSJHQwenASR/AudioLoader.swift"
"$VERA_CACHED_BIN"

vera_build_cached_bin "ModelInstallIntegritySmoke" 1 "" "" \
  --compile "$task_native_dir/scripts/ModelInstallIntegritySmoke.swift"
"$VERA_CACHED_BIN"

vera_build_cached_bin "RecordingSmoke" 1 "" "" \
  --compile "$task_native_dir/scripts/RecordingSmoke.swift"
"$VERA_CACHED_BIN"

vera_build_cached_bin "VaultNavigationSmoke" 1 "" "" \
  --compile "$task_native_dir/scripts/VaultNavigationSmoke.swift"
"$VERA_CACHED_BIN"

vera_ensure_speaker_vault_obj "$task_native_dir"
vera_ensure_speaker_matcher_obj "$task_native_dir" ""
vera_ensure_obj "SpeakerLocalCoordinator" 1 "" \
  "$task_native_dir/Sources/DesktopHost/SpeakerLocalCoordinator.swift" \
  "$task_native_dir/Sources/DesktopHost/SpeakerVault.swift" \
  "$task_native_dir/Sources/DesktopHost/SpeakerMatcher.swift"
r7_coord_obj="$VERA_LAST_OBJ"

vera_build_cached_bin "NativePerfR7TapVaultOutboxSmoke" 1 "" "" \
  --objs "$VERA_SPEAKER_VAULT_OBJ" "$VERA_SPEAKER_MATCHER_OBJ" "$r7_coord_obj" \
  --compile "$task_native_dir/scripts/NativePerfR7TapVaultOutboxSmoke.swift" \
  --peers "$task_native_dir/Sources/DesktopHost/SpeakerVault.swift" \
          "$task_native_dir/Sources/DesktopHost/SpeakerMatcher.swift" \
          "$task_native_dir/Sources/DesktopHost/SpeakerLocalCoordinator.swift"
"$VERA_CACHED_BIN"
