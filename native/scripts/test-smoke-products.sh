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

# Simulate a cached CLT-only build with an old optional artifact left behind.
# The desktop staging step consumes any nonempty metallib it finds.
task_fixture="$tmp/qwen-cache"
mkdir -p "$task_fixture"/{bin,tools,native/{scripts,build,QwenASR/Sources}}
cp "${0:A:h}/build-qwen-asr.sh" "$task_fixture/native/scripts/"
cp "${0:A:h:h:h}/tools/build_fingerprint.py" "$task_fixture/tools/"
(
  cd "$task_fixture"
  export PATH="$PWD/bin:/usr/bin:/bin"
  unset ZSJH_CLEAN_BUILD ZSJH_FORCE_QWEN_BUILD
  printf '#!/bin/sh\nexit 1\n' > bin/xcrun
  printf '#!/bin/sh\necho fixture\n' > bin/swiftc
  printf '#!/bin/sh\nexit 42\n' > bin/swift
  printf '#!/bin/sh\nexit 0\n' > native/build/ZSJHQwenASR
  chmod +x bin/{xcrun,swiftc,swift} native/build/ZSJHQwenASR
  print '// placeholder' > native/QwenASR/Package.swift
  print '{}' > native/build/mlx-default-shaders.json
  print stale > native/build/mlx.metallib
  /usr/bin/python3 tools/build_fingerprint.py --context 'fixture|metal=0' --save native/build/.qwen.stamp \
    native/QwenASR/Sources native/QwenASR/Package.swift native/scripts/build-qwen-asr.sh \
    native/build/ZSJHQwenASR native/build/mlx-default-shaders.json
  /bin/zsh -f native/scripts/build-qwen-asr.sh >/dev/null
  [[ ! -e native/build/mlx.metallib && -s native/build/mlx-default-shaders.json ]] ||
    _vera_cache_die "A CLT-only cache hit must remove stale Metal libraries and retain JSON shaders"
)
print "PASS: Qwen cache hits remove obsolete Metal libraries"
