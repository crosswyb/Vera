#!/bin/zsh
set -euo pipefail
source "${0:A:h:h}/scripts/_smoke_cache.sh"
tmp="$(mktemp -d "${TMPDIR:-/tmp}/vera-mixed-products.XXXXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT
VERA_NATIVE_DIR="$tmp"
VERA_SWIFTC_VER=fixture
_vera_cache_version=fixture
bin="$tmp/.build/debug"
mkdir -p "$bin/AudioCore.swiftmodule" "$bin/AudioCore.build"
print -r -- old > "$bin/libAudioCore.a"
print -r -- legacy > "$bin/AudioCore.build/Legacy.swift.o"
print -r -- current > "$bin/AudioCore.o"
print -r -- module > "$bin/AudioCore.swiftmodule/arm64-apple-macos.swiftmodule"
_vera_use_swiftpm_audiocore
[[ "$VERA_AUDIOCORE_LINK_FLAGS[1]" == "$bin/AudioCore.o" ]] || _vera_cache_die "Picked stale archive over Swift Build object"
key="$VERA_AUDIOCORE_KEY"
print -r -- updated > "$bin/AudioCore.o"
_vera_use_swiftpm_audiocore
[[ "$key" != "$VERA_AUDIOCORE_KEY" ]] || _vera_cache_die "Relink missed changed object"
mkdir -p "$bin/Modules"
mv "$bin/AudioCore.swiftmodule/arm64-apple-macos.swiftmodule" "$bin/Modules/AudioCore.swiftmodule"
_vera_use_swiftpm_audiocore
[[ "$VERA_AUDIOCORE_LINK_FLAGS[1]" == "$bin/AudioCore.build/Legacy.swift.o" ]] || _vera_cache_die "Missed native SwiftPM object layout"
# If neither automatic-library object exists, a current archive remains valid.
rm "$bin/AudioCore.build/Legacy.swift.o"
print -r -- fresh > "$bin/libAudioCore.a"
_vera_use_swiftpm_audiocore
[[ "$VERA_AUDIOCORE_LINK_FLAGS[1]" == "$bin/libAudioCore.a" ]] || _vera_cache_die "Fresh archive not reused"
/usr/bin/touch -t 200001020304 "$bin/libAudioCore.a"
if _vera_use_swiftpm_audiocore; then
  _vera_cache_die "A stale archive must trigger the independent AudioCore build"
fi
print "PASS: SwiftPM module and link products stay paired across partial rebuilds"
