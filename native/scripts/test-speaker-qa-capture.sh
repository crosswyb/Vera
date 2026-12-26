#!/bin/zsh
set -euo pipefail
root="${0:A:h:h}"
if [[ $# != 1 ]]; then
  print -u2 "Pass the independently approved local CoreML bundle (no audio paths)."
  exit 64
fi
source "$root/scripts/_smoke_cache.sh"
tmp="$(mktemp -d "${TMPDIR:-/tmp}/vera-speaker-qa-capture.XXXXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT
if [[ "${VERA_NO_SMOKE_CACHE:-0}" == "1" ]]; then
  spm_scratch="$tmp/spm"
else
  spm_scratch="$root/.build/lab-qa-capture"
fi
swift build --product SpeakerWorker --package-path "$root" --scratch-path "$spm_scratch" \
   -Xswiftc -DVERA_SPEAKER_QA -Xswiftc -DVERA_SPEAKER_WORKER_LAB
bin="$(swift build --show-bin-path --package-path "$root" --scratch-path "$spm_scratch" \
   -Xswiftc -DVERA_SPEAKER_QA -Xswiftc -DVERA_SPEAKER_WORKER_LAB)"
capture_bin=""
vera_smoke_compile "$root" "SpeakerQACaptureSmoke" "$tmp/capture" capture_bin -- \
  -parse-as-library -swift-version 5 -target arm64-apple-macos26.0 \
  -DVERA_SPEAKER_QA -DVERA_SPEAKER_WORKER_LAB -- \
  "$root"/Sources/AudioCore/*.swift \
  "$root/scripts/SpeakerQACaptureSmoke.swift"
"$capture_bin" "$tmp" "$bin/SpeakerWorker" "$1"
