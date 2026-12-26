#!/bin/zsh
set -euo pipefail
task_native_dir="${0:A:h:h}"
task_source="$task_native_dir/Assets/AppIcon/AppIcon.png"
task_iconset="$task_native_dir/build/AppIcon.iconset"
task_icns="$task_native_dir/build/AppIcon.icns"
if [[ ! -f "$task_source" ]]; then
  print -u2 -- "Missing app icon artwork: $task_source"
  exit 66
fi
task_stamp="$task_native_dir/build/.icon.stamp"
task_key=(/usr/bin/python3 "$task_native_dir/../tools/build_fingerprint.py")
task_inputs=("$task_source" "$task_native_dir/scripts/build-icon.sh" "$task_icns")
if [[ "${ZSJH_CLEAN_BUILD:-0}" != "1" && -s "$task_icns" ]] &&
    "${task_key[@]}" --check "$task_stamp" "${task_inputs[@]}"; then
  print -r -- "$task_icns"
  exit 0
fi
mkdir -p "$task_iconset"
for task_size in 16 32 128 256 512; do
  /usr/bin/sips -z "$task_size" "$task_size" "$task_source" \
    --out "$task_iconset/icon_${task_size}x${task_size}.png" >/dev/null
  task_retina=$((task_size * 2))
  /usr/bin/sips -z "$task_retina" "$task_retina" "$task_source" \
    --out "$task_iconset/icon_${task_size}x${task_size}@2x.png" >/dev/null
done
/usr/bin/iconutil --convert icns --output "$task_native_dir/build/AppIcon.icns" "$task_iconset"
"${task_key[@]}" --save "$task_stamp" "${task_inputs[@]}"
print -r -- "$task_icns"
