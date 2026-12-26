#!/bin/zsh
set -euo pipefail
root="${0:A:h:h}"
if [[ $# != 1 ]]; then
  print -u2 "Pass the locally approved LS-EEND DIHARD III .mlmodelc; never pass audio."
  exit 64
fi
source "$root/scripts/_smoke_cache.sh"
vera_smoke_cache_init "$root"
spm_cache="$VERA_SMOKE_CACHE_DIR/spm-worker-lab"
tmp="$(mktemp -d "${TMPDIR:-/tmp}/vera-speaker-worker-lab.XXXXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT
print -r -- "$$" > "$tmp/.vera-speaker-worker-build-v1"
swift build --product SpeakerWorker --package-path "$root" --scratch-path "$spm_cache" -Xswiftc -DVERA_SPEAKER_WORKER_LAB
bin="$(swift build --show-bin-path --product SpeakerWorker --package-path "$root" --scratch-path "$spm_cache" -Xswiftc -DVERA_SPEAKER_WORKER_LAB)"
swiftc -parse-as-library -swift-version 5 -DVERA_SPEAKER_WORKER_LAB -target arm64-apple-macos26.0 \
  "$root/Sources/AudioCore/SpeakerPeerChannel.swift" "$root/Sources/AudioCore/SpeakerWorkerLabWire.swift" \
  "$root/scripts/SpeakerWorkerLabSmoke.swift" -o "$tmp/host"
"$tmp/host" "$bin/SpeakerWorker" "$1"
