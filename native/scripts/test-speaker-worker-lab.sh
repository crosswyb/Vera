#!/bin/zsh
set -euo pipefail
root="${0:A:h:h}"
if [[ $# != 1 ]]; then
  print -u2 "Pass the locally approved LS-EEND DIHARD III .mlmodelc; never pass audio."
  exit 64
fi
source "$root/scripts/_smoke_cache.sh"
tmp="$(mktemp -d "${TMPDIR:-/tmp}/vera-speaker-worker-lab.XXXXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT
print -r -- "$$" > "$tmp/.vera-speaker-worker-build-v1"
if [[ "${VERA_NO_SMOKE_CACHE:-0}" == "1" ]]; then
  spm_scratch="$tmp/spm"
else
  spm_scratch="$root/.build/lab-speaker-worker"
fi
swift build --product SpeakerWorker --package-path "$root" --scratch-path "$spm_scratch" -Xswiftc -DVERA_SPEAKER_WORKER_LAB
bin="$(swift build --show-bin-path --package-path "$root" --scratch-path "$spm_scratch" -Xswiftc -DVERA_SPEAKER_WORKER_LAB)"
host_bin=""
vera_smoke_compile "$root" "SpeakerWorkerLabSmoke" "$tmp/host" host_bin -- \
  -parse-as-library -swift-version 5 -DVERA_SPEAKER_WORKER_LAB -target arm64-apple-macos26.0 -- \
  "$root/Sources/AudioCore/SpeakerPeerChannel.swift" "$root/Sources/AudioCore/SpeakerWorkerLabWire.swift" \
  "$root/scripts/SpeakerWorkerLabSmoke.swift"
"$host_bin" "$bin/SpeakerWorker" "$1"
