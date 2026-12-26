#!/bin/zsh
# Create a distributable archive of an already verified app, never user state.
set -euo pipefail
task_native_dir="${0:A:h:h}"
task_app_dir="${1:-$task_native_dir/build/真实交互.app}"
task_output_dir="${2:-$task_native_dir/build/distribution}"
task_python="${ZSJH_BUILD_PYTHON:-$task_native_dir/../.venv-live/bin/python}"
[[ -d "$task_app_dir/Contents" ]] || { print -u2 -- "App bundle not found: $task_app_dir"; exit 64; }
task_app_dir="${task_app_dir:A}"

# Run initial source+app privacy scan and deep signature verification in parallel.
"$task_python" "$task_native_dir/../tools/release_privacy.py" --source-root "$task_native_dir/.." --git-ref HEAD --app "$task_app_dir" &
task_privacy_pid=$!
codesign --verify --deep --strict "$task_app_dir" &
task_codesign_pid=$!
task_privacy_rc=0
task_codesign_rc=0
wait "$task_privacy_pid" || task_privacy_rc=$?
wait "$task_codesign_pid" || task_codesign_rc=$?
(( task_privacy_rc == 0 )) || exit "$task_privacy_rc"
(( task_codesign_rc == 0 )) || exit "$task_codesign_rc"

task_version="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$task_app_dir/Contents/Info.plist")"
task_build="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleVersion' "$task_app_dir/Contents/Info.plist")"
task_product="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleName' "$task_app_dir/Contents/Info.plist")"
task_display_name="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleDisplayName' "$task_app_dir/Contents/Info.plist")"
[[ "$task_product" == 真实交互 && "$task_display_name" == 真实交互 ]] || { print -u2 -- "Expected the Chinese application name for Vera."; exit 64; }
task_name="Vera-${task_version}-build${task_build}-apple-silicon"
mkdir -p "$task_output_dir" "$task_native_dir/build"
for task_suffix in dmg zip SHA256SUMS.txt; do
  [[ ! -e "$task_output_dir/$task_name.$task_suffix" ]] || { print -u2 -- "Refusing to replace existing release: $task_name.$task_suffix"; exit 65; }
done

task_work_dir="$(mktemp -d "$task_native_dir/build/distribution-stage.XXXXXX")"
task_stage="$task_work_dir/stage"
task_stage_extras="$task_work_dir/stage-extras"
task_stage_meta="$task_work_dir/meta"
mkdir -p "$task_stage" "$task_stage_extras" "$task_stage_meta"
task_dmg_pid=""
task_zip_pid=""
_vera_package_cleanup() {
  if [[ -n "$task_dmg_pid" ]]; then
    kill "$task_dmg_pid" 2>/dev/null || true
    wait "$task_dmg_pid" 2>/dev/null || true
  fi
  if [[ -n "$task_zip_pid" ]]; then
    kill "$task_zip_pid" 2>/dev/null || true
    wait "$task_zip_pid" 2>/dev/null || true
  fi
  rm -rf "$task_work_dir"
}
trap '_vera_package_cleanup' EXIT

# Clone the verified app bundle via APFS copy-on-write, falling back to ditto on non-APFS or cross-volume copies.
if ! cp -cRp "$task_app_dir" "$task_stage/真实交互.app" 2>/dev/null; then
  rm -rf "$task_stage/真实交互.app"
  ditto "$task_app_dir" "$task_stage/真实交互.app"
fi
cp "$task_native_dir/DISTRIBUTION.md" "$task_stage/安装与首次使用.md"
ln -s /Applications "$task_stage/Applications"

# The source app bundle was already scanned above; scan newly staged extras (and optionally re-scan the staged app).
cp -p "$task_stage/安装与首次使用.md" "$task_stage_extras/安装与首次使用.md"
ln -s /Applications "$task_stage_extras/Applications"
"$task_python" "$task_native_dir/../tools/release_privacy.py" --app "$task_stage_extras"
if [[ "${VERA_DOUBLE_SCAN_STAGE:-0}" == "1" ]]; then
  "$task_python" "$task_native_dir/../tools/release_privacy.py" --app "$task_stage/真实交互.app"
fi

# Build and verify DMG and ZIP artifacts in parallel; hash each artifact immediately upon completion.
(
  hdiutil create -quiet -volname "Vera" -srcfolder "$task_stage" -format UDZO "$task_output_dir/$task_name.dmg"
  hdiutil verify -quiet "$task_output_dir/$task_name.dmg"
  (cd "$task_output_dir" && shasum -a 256 "$task_name.dmg") > "$task_stage_meta/dmg.sha256"
) &
task_dmg_pid=$!

(
  ditto -c -k --sequesterRsrc "$task_stage" "$task_output_dir/$task_name.zip"
  "$task_python" "$task_native_dir/../tools/release_privacy.py" --archive "$task_output_dir/$task_name.zip"
  (cd "$task_output_dir" && shasum -a 256 "$task_name.zip") > "$task_stage_meta/zip.sha256"
) &
task_zip_pid=$!

task_dmg_rc=0
task_zip_rc=0
wait "$task_dmg_pid" || task_dmg_rc=$?
task_dmg_pid=""
wait "$task_zip_pid" || task_zip_rc=$?
task_zip_pid=""
(( task_dmg_rc == 0 )) || exit "$task_dmg_rc"
(( task_zip_rc == 0 )) || exit "$task_zip_rc"

cat "$task_stage_meta/dmg.sha256" "$task_stage_meta/zip.sha256" > "$task_output_dir/$task_name.SHA256SUMS.txt"
print -r -- "$task_output_dir/$task_name.dmg"
print -r -- "$task_output_dir/$task_name.zip"
