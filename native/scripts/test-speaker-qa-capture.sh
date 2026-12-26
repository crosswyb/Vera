#!/bin/zsh
set -euo pipefail
root="${0:A:h:h}"
if [[ $# != 1 ]]; then
  print -u2 "Pass the independently approved local CoreML bundle (no audio paths)."
  exit 64
fi
source "$root/scripts/_smoke_cache.sh"
vera_smoke_cache_init "$root"
spm_cache="$VERA_SMOKE_CACHE_DIR/spm-qa-capture"
tmp="$(mktemp -d "${TMPDIR:-/tmp}/vera-speaker-qa-capture.XXXXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT
swift build --product SpeakerWorker --package-path "$root" --scratch-path "$spm_cache" \
   -Xswiftc -DVERA_SPEAKER_QA -Xswiftc -DVERA_SPEAKER_WORKER_LAB
bin="$(swift build --show-bin-path --package-path "$root" --scratch-path "$spm_cache" \
   -Xswiftc -DVERA_SPEAKER_QA -Xswiftc -DVERA_SPEAKER_WORKER_LAB)"
swiftc -parse-as-library -swift-version 5 -target arm64-apple-macos26.0 \
  -DVERA_SPEAKER_QA -DVERA_SPEAKER_WORKER_LAB "$root"/Sources/AudioCore/*.swift \
  "$root/scripts/SpeakerQACaptureSmoke.swift" -o "$tmp/capture"
"$tmp/capture" "$tmp" "$bin/SpeakerWorker" "$1"
