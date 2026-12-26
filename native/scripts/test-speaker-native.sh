#!/bin/zsh
set -euo pipefail
root="${0:A:h:h}"
tmp="$(mktemp -d "${TMPDIR:-/tmp}/vera-speaker-native.XXXXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT
if [[ "${VERA_SKIP_SWIFTPM_BUILD:-0}" != "1" ]]; then
  swift build --package-path "$root" --target AudioCore >/dev/null
fi
bin_dir="$(swift build --package-path "$root" --show-bin-path)"
if [[ -f "$bin_dir/libAudioCore.a" || -f "$bin_dir/libAudioCore.dylib" ]]; then
  audio_link_inputs=(-L "$bin_dir" -lAudioCore)
else
  audio_link_inputs=("$bin_dir"/AudioCore.build/*.swift.o(N))
  if (( ${#audio_link_inputs} == 0 )); then
    print -u2 "AudioCore build products are missing from $bin_dir"
    exit 1
  fi
fi
swiftc -parse-as-library -swift-version 5 -target arm64-apple-macos26.0 \
  -I "$bin_dir" -I "$bin_dir/Modules" "${audio_link_inputs[@]}" \
  "$root/Sources/DesktopHost/SpeakerVault.swift" \
  "$root/scripts/SpeakerNativeSmoke.swift" -o "$tmp/native-smoke"
"$tmp/native-smoke"
swiftc -parse-as-library -swift-version 5 -target arm64-apple-macos26.0 \
  "$root/Sources/AudioCore/SpeakerPeerChannel.swift" "$root/scripts/SpeakerTopologySmoke.swift" -o "$tmp/ipc-smoke"
"$tmp/ipc-smoke"
