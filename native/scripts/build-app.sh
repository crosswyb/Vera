#!/bin/zsh
set -euo pipefail
task_native_dir="${0:A:h:h}"
task_invoked_project_dir="${0:a:h:h:h}"
task_project_dir="${task_native_dir:h}"
task_app_dir="$task_native_dir/build/ZSJHAudioHelper.app"
task_stamp_file="$task_native_dir/build/.build-app.stamp"

_vera_build_app_fingerprint() {
  local swiftc_ver
  swiftc_ver="$(swiftc --version 2>&1)"
  local -a inputs=(
    "$task_native_dir/Package.swift"
    "$task_native_dir/Info.plist"
    "$task_native_dir/scripts/build-app.sh"
    "$task_native_dir/../third_party/cicada/LICENSE"
    "$task_native_dir/../third_party/cicada/UPSTREAM.md"
  )
  if [[ -f "$task_native_dir/Package.resolved" ]]; then
    inputs+=("$task_native_dir/Package.resolved")
  fi
  local -a source_files=()
  while IFS= read -r -d '' task_file; do
    source_files+=("$task_file")
  done < <(find "$task_native_dir/Sources" -type f -print0 | LC_ALL=C sort -z)
  inputs+=("${source_files[@]}")
  {
    print -r -- "vera-build-app-v1"
    print -r -- "$swiftc_ver"
    print -r -- "$task_invoked_project_dir"
    print -r -- "$task_project_dir"
    local item
    for item in "${inputs[@]}"; do
      print -r -- "${item#$task_project_dir/}"
    done
    shasum -a 256 -- "${inputs[@]}" | awk '{print $1}'
  } | shasum -a 256 | awk '{print $1}'
}

_vera_app_output_key() {
  /usr/bin/python3 "$task_project_dir/tools/build_fingerprint.py" \
    "$1/AudioHelper" "$1/DesktopHost" "$1/SpeakerWorker" "$task_app_dir"
}

task_fingerprint="$(_vera_build_app_fingerprint)"

if [[ "${ZSJH_CLEAN_BUILD:-0}" != "1" && -f "$task_stamp_file" ]]; then
  task_cached_fp=""
  task_cached_bin_dir=""
  task_cached_outputs=""
  {
    IFS= read -r task_cached_fp || true
    IFS= read -r task_cached_bin_dir || true
    IFS= read -r task_cached_outputs || true
  } < "$task_stamp_file"
  if [[ "$task_cached_fp" == "$task_fingerprint" \
        && -n "$task_cached_bin_dir" \
        && -x "$task_cached_bin_dir/AudioHelper" \
        && -x "$task_cached_bin_dir/DesktopHost" \
        && -x "$task_cached_bin_dir/SpeakerWorker" \
        && -x "$task_app_dir/Contents/MacOS/AudioHelper" \
        && -s "$task_app_dir/Contents/Info.plist" \
        && -s "$task_app_dir/Contents/Resources/Cicada-LICENSE" \
        && -s "$task_app_dir/Contents/Resources/Cicada-UPSTREAM.md" \
        && -s "$task_app_dir/Contents/Resources/speech-probe-zh-CN.wav" \
        && -s "$task_app_dir/Contents/Resources/speech-probe-zh-CN.txt" \
        && -f "$task_app_dir/Contents/_CodeSignature/CodeResources" \
        && -n "$task_cached_outputs" && "$task_cached_outputs" == "$(_vera_app_output_key "$task_cached_bin_dir")" ]]; then
    print -r -- "$task_app_dir"
    exit 0
  fi
fi

if [[ "${ZSJH_CLEAN_BUILD:-0}" == "1" ]]; then
  rm -f -- "$task_stamp_file"
fi

task_build_flags=(-c release -Xswiftc -gnone)
# Map both spellings when the checkout is reached through a symlink.
for task_source_dir in "$task_invoked_project_dir" "$task_project_dir"; do
  task_build_flags+=(-Xswiftc -file-prefix-map -Xswiftc "$task_source_dir=/Vera")
  task_build_flags+=(-Xswiftc -debug-prefix-map -Xswiftc "$task_source_dir=/Vera")
done
swift build --package-path "$task_native_dir" "${task_build_flags[@]}"
task_bin_dir="$(swift build --package-path "$task_native_dir" -c release --show-bin-path)"
mkdir -p "$task_app_dir/Contents/MacOS" "$task_app_dir/Contents/Resources"
cp "$task_native_dir/Info.plist" "$task_app_dir/Contents/Info.plist"
cp "$task_bin_dir/AudioHelper" "$task_app_dir/Contents/MacOS/AudioHelper"
xcrun strip -S "$task_app_dir/Contents/MacOS/AudioHelper"
cp "$task_native_dir/../third_party/cicada/LICENSE" "$task_app_dir/Contents/Resources/Cicada-LICENSE"
cp "$task_native_dir/../third_party/cicada/UPSTREAM.md" "$task_app_dir/Contents/Resources/Cicada-UPSTREAM.md"
for task_sample in speech-probe-zh-CN.wav speech-probe-zh-CN.txt; do
  cp "$task_native_dir/Sources/AudioCore/Resources/$task_sample" "$task_app_dir/Contents/Resources/$task_sample"
done
if LC_ALL=C /usr/bin/strings "$task_app_dir/Contents/MacOS/AudioHelper" | /usr/bin/grep -E '/(Users|home)/[^/[:space:]]+/' >/dev/null; then
  print -u2 -- "AudioHelper contains a local build path; refusing to sign."
  exit 1
fi
codesign --force --sign - --identifier com.zsjh.audiohelper "$task_app_dir"

task_stamp_tmp="$(mktemp "$task_native_dir/build/.build-app.stamp.XXXXXXXX")"
{
  print -r -- "$task_fingerprint"
  print -r -- "$task_bin_dir"
  _vera_app_output_key "$task_bin_dir"
} > "$task_stamp_tmp"
mv -f -- "$task_stamp_tmp" "$task_stamp_file"

print -r -- "$task_app_dir"
