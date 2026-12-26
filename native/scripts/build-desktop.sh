#!/bin/zsh
set -euo pipefail
task_native_dir="${0:A:h:h}"
task_backend_dir="${1:-$task_native_dir/build/backend-dist/zsjh-workbench-backend}"
if [[ ! -x "$task_backend_dir/zsjh-workbench-backend" ]]; then
  print -u2 -- "Pass the PyInstaller onedir directory containing zsjh-workbench-backend."
  exit 64
fi

/bin/zsh "$task_native_dir/scripts/build-app.sh"

# Each helper owns its own input and output checks, including forced builds.
/bin/zsh "$task_native_dir/scripts/build-qwen-asr.sh"
/bin/zsh "$task_native_dir/scripts/build-icon.sh"

# Reuse resolved release bin path from build-app.sh stamp when valid to avoid an extra swift build invocation.
task_bin_dir=""
task_app_stamp="$task_native_dir/build/.build-app.stamp"
if [[ -f "$task_app_stamp" ]]; then
  task_stamp_fp=""
  {
    IFS= read -r task_stamp_fp || true
    IFS= read -r task_bin_dir || true
  } < "$task_app_stamp"
fi
if [[ -z "$task_bin_dir" || ! -x "$task_bin_dir/DesktopHost" || ! -x "$task_bin_dir/SpeakerWorker" ]]; then
  task_bin_dir="$(swift build --package-path "$task_native_dir" -c release --show-bin-path)"
fi

task_app_dir="$task_native_dir/build/真实交互.app"
mkdir -p "$task_app_dir/Contents/MacOS" "$task_app_dir/Contents/Helpers" "$task_app_dir/Contents/Resources"
cp "$task_native_dir/DesktopInfo.plist" "$task_app_dir/Contents/Info.plist"
task_source_revision="$(git -C "$task_native_dir/.." rev-parse HEAD 2>/dev/null || print unknown)"
/usr/libexec/PlistBuddy -c "Add :ZSJHSourceRevision string $task_source_revision" "$task_app_dir/Contents/Info.plist"
cp "$task_native_dir/build/AppIcon.icns" "$task_app_dir/Contents/Resources/AppIcon.icns"
cp "$task_bin_dir/DesktopHost" "$task_app_dir/Contents/MacOS/DesktopHost"
xcrun strip -S "$task_app_dir/Contents/MacOS/DesktopHost"
if LC_ALL=C /usr/bin/strings "$task_app_dir/Contents/MacOS/DesktopHost" | /usr/bin/grep -E '/(Users|home)/[^/[:space:]]+/' >/dev/null; then
  print -u2 -- "DesktopHost contains a local build path; refusing to sign."
  exit 1
fi
cp "$task_native_dir/build/ZSJHQwenASR" "$task_app_dir/Contents/Helpers/ZSJHQwenASR"
chmod 0755 "$task_app_dir/Contents/Helpers/ZSJHQwenASR"
codesign --force --sign - --identifier com.zsjh.qwenasr "$task_app_dir/Contents/Helpers/ZSJHQwenASR"
cp "$task_bin_dir/SpeakerWorker" "$task_app_dir/Contents/Helpers/SpeakerWorker"
xcrun strip -S "$task_app_dir/Contents/Helpers/SpeakerWorker"
if LC_ALL=C /usr/bin/strings "$task_app_dir/Contents/Helpers/SpeakerWorker" | /usr/bin/grep -E '/(Users|home)/[^/[:space:]]+/' >/dev/null; then
  print -u2 -- "SpeakerWorker contains a local build path; refusing to sign."
  exit 1
fi
chmod 0755 "$task_app_dir/Contents/Helpers/SpeakerWorker"
codesign --force --sign - --identifier com.zsjh.speakerworker "$task_app_dir/Contents/Helpers/SpeakerWorker"
cp "$task_native_dir/build/mlx-default-shaders.json" "$task_app_dir/Contents/Resources/mlx-default-shaders.json"
if [[ -s "$task_native_dir/build/mlx.metallib" ]]; then
  cp "$task_native_dir/build/mlx.metallib" "$task_app_dir/Contents/Resources/mlx.metallib"
else
  rm -f -- "$task_app_dir/Contents/Resources/mlx.metallib"
fi

_vera_tree_fingerprint() {
  local -a flags=()
  if [[ "$2" == "1" ]]; then
    flags+=(--ignore-ds-store)
  fi
  /usr/bin/python3 "$task_native_dir/../tools/build_fingerprint.py" "${flags[@]}" "$1"
}

# Sync selected build resources via incremental fingerprint skip + APFS copy-on-write (cp -cRp) with ditto fallback.
# Stamps live outside the .app bundle under native/build/.desktop-sync-stamps/ and never touch user state.
task_sync_stamp_dir="$task_native_dir/build/.desktop-sync-stamps"
mkdir -p "$task_sync_stamp_dir"

_vera_sync_bundle_tree() {
  local name="$1"
  local src_abs="${2:A}"
  local dst_dir="$3"
  local sentinel_rel="$4"
  local ignore_ds_store="$5"
  local stamp_file="$task_sync_stamp_dir/${name}.stamp"
  local src_fp
  src_fp="$(_vera_tree_fingerprint "$src_abs" "$ignore_ds_store")"

  if [[ "${ZSJH_CLEAN_BUILD:-0}" != "1" && -d "$dst_dir" && -e "$dst_dir/$sentinel_rel" && -f "$stamp_file" ]]; then
    local cached_src_fp="" cached_dst_fp=""
    {
      IFS= read -r cached_src_fp || true
      IFS= read -r cached_dst_fp || true
    } < "$stamp_file"
    if [[ "$cached_src_fp" == "$src_fp" && -n "$cached_dst_fp" ]]; then
      local current_dst_fp
      current_dst_fp="$(_vera_tree_fingerprint "$dst_dir" "$ignore_ds_store")"
      if [[ "$current_dst_fp" == "$cached_dst_fp" ]]; then
        return 0
      fi
    fi
  fi

  rm -rf -- "$dst_dir"
  if ! /bin/cp -cRp "$src_abs" "$dst_dir" 2>/dev/null; then
    rm -rf -- "$dst_dir"
    ditto "$src_abs" "$dst_dir"
  fi
  if [[ "$ignore_ds_store" == "1" ]]; then
    find "$dst_dir" -name '.DS_Store' -delete
  fi

  local synced_dst_fp
  synced_dst_fp="$(_vera_tree_fingerprint "$dst_dir" "$ignore_ds_store")"
  if [[ "$synced_dst_fp" != "$src_fp" ]]; then
    print -u2 -- "Staged $name content does not match its source."
    return 1
  fi
  local stamp_tmp
  stamp_tmp="$(mktemp "$task_sync_stamp_dir/.${name}.stamp.XXXXXXXX")"
  {
    print -r -- "$src_fp"
    print -r -- "$synced_dst_fp"
  } > "$stamp_tmp"
  mv -f -- "$stamp_tmp" "$stamp_file"
}

_vera_sync_bundle_tree "backend" "$task_backend_dir" "$task_app_dir/Contents/Resources/backend" "zsjh-workbench-backend" "0"
_vera_sync_bundle_tree "audiohelper" "$task_native_dir/build/ZSJHAudioHelper.app" "$task_app_dir/Contents/Resources/ZSJHAudioHelper.app" "Contents/MacOS/AudioHelper" "0"
_vera_sync_bundle_tree "thirdparty" "$task_native_dir/../third_party" "$task_app_dir/Contents/Resources/ThirdParty" "." "1"

cp "$task_native_dir/../LICENSE" "$task_app_dir/Contents/Resources/LICENSE"
test -s "$task_app_dir/Contents/Resources/ZSJHAudioHelper.app/Contents/Resources/speech-probe-zh-CN.wav"
task_python="${ZSJH_BUILD_PYTHON:-$task_native_dir/../.venv-live/bin/python}"
"$task_python" "$task_native_dir/../tools/release_privacy.py" --app "$task_app_dir"
codesign --force --sign - --identifier com.zsjh.workbench "$task_app_dir"
codesign --verify --deep --strict "$task_app_dir"
print -r -- "$task_app_dir"
