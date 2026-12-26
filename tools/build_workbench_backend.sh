#!/bin/zsh
set -euo pipefail
task_project_dir="${0:A:h:h}"
task_python="${ZSJH_BUILD_PYTHON:-$task_project_dir/.venv-live/bin/python}"
"$task_python" - "$task_project_dir" <<'PYBUILD'
from importlib.metadata import version
from pathlib import Path
import sys
from packaging.requirements import Requirement

root = Path(sys.argv[1])
required, = (
    Requirement(line) for line in (root / "requirements-workbench.txt").read_text().splitlines()
    if line.startswith("filelock")
)
locked, = (
    line.split("==", 1)[1] for line in (root / "requirements-build.lock").read_text().splitlines()
    if line.startswith("filelock==")
)
installed = version("filelock")
if installed != locked or not required.specifier.contains(installed):
    raise SystemExit("Build Python filelock must match requirements-build.lock and the runtime requirement.")
PYBUILD
if [[ -f "$task_project_dir/frontend/package.json" ]]; then
  task_frontend_stamp="$task_project_dir/native/build/.frontend.stamp"
  task_frontend_files=(
    "$task_project_dir/frontend/src" "$task_project_dir/frontend/index.html"
    "$task_project_dir/frontend/package.json" "$task_project_dir/frontend/pnpm-lock.yaml"
    "$task_project_dir/frontend/pnpm-workspace.yaml" "$task_project_dir/frontend/vite.config.ts"
    "$task_project_dir/frontend/tsconfig.json" "$task_project_dir/static/app"
  )
  if [[ "${ZSJH_CLEAN_BUILD:-0}" == "1" || "${ZSJH_FORCE_FRONTEND_BUILD:-0}" == "1" ]] ||
      ! "$task_python" "$task_project_dir/tools/build_fingerprint.py" --check "$task_frontend_stamp" "${task_frontend_files[@]}"; then
    if command -v pnpm >/dev/null 2>&1; then
      if [[ ! -d "$task_project_dir/frontend/node_modules" ]]; then
        pnpm --dir "$task_project_dir/frontend" install --frozen-lockfile
      fi
      pnpm --dir "$task_project_dir/frontend" build
      "$task_python" "$task_project_dir/tools/build_fingerprint.py" --save "$task_frontend_stamp" "${task_frontend_files[@]}"
    else
      print -u2 -- "WARNING: pnpm not found in PATH; reusing prebuilt static/app/ artifacts."
    fi
  fi
fi
if [[ ! -s "$task_project_dir/static/app/workbench.js" || ! -s "$task_project_dir/static/app/workbench.css" ]]; then
  print -u2 -- "Missing built frontend assets under static/app/. Run 'pnpm --dir frontend build' first."
  exit 64
fi
# Some bundled Python runtimes load a sibling rejection list when constructing
# any SSLContext. Keep that runtime policy available at the frozen ssl.py path.
task_ssl_policy="$("$task_python" -c 'import ssl; from pathlib import Path; p = Path(ssl.__file__).with_name("codex-rejected-cas.pem"); print(p if p.is_file() else "")')"
task_runtime_data=()
if [[ -n "$task_ssl_policy" ]]; then
  task_runtime_data+=(--add-data "$task_ssl_policy:.")
fi
mkdir -p "$task_project_dir/native/build"
task_backend_revision_file="$task_project_dir/native/build/BACKEND_REVISION"
rm -f "$task_backend_revision_file"
task_backend_rev="$(git -C "$task_project_dir" rev-parse HEAD 2>/dev/null || true)"
if [[ "$task_backend_rev" =~ ^[0-9a-f]{40}$ ]]; then
  if [[ -n "$(git -C "$task_project_dir" status --porcelain 2>/dev/null || true)" ]]; then
    task_backend_rev="${task_backend_rev}-dirty"
  fi
  print -r -- "$task_backend_rev" > "$task_backend_revision_file"
  task_runtime_data+=(--add-data "$task_backend_revision_file:.")
fi
task_pyinstaller_flags=(--noconfirm --onedir)
if [[ "${ZSJH_CLEAN_BUILD:-0}" == "1" || ! -d "$task_project_dir/native/build/backend-work" \
      || "$task_project_dir/requirements-build.lock" -nt "$task_project_dir/native/build/backend-work" \
      || "$task_project_dir/requirements-workbench.txt" -nt "$task_project_dir/native/build/backend-work" ]]; then
  task_pyinstaller_flags+=(--clean)
fi
"$task_python" -m PyInstaller "${task_pyinstaller_flags[@]}" \
  --name zsjh-workbench-backend \
  --paths "$task_project_dir" \
  --distpath "$task_project_dir/native/build/backend-dist" \
  --workpath "$task_project_dir/native/build/backend-work" \
  --specpath "$task_project_dir/native/build" \
  --add-data "$task_project_dir/templates:templates" \
  --add-data "$task_project_dir/static:static" \
  "${task_runtime_data[@]}" \
  --exclude-module livekit --exclude-module torch --exclude-module numpy \
  --exclude-module scipy --exclude-module grpc --exclude-module matplotlib \
  --exclude-module IPython --exclude-module pytest \
  --exclude-module pygments --exclude-module setuptools --exclude-module rich \
  --exclude-module markdown_it --exclude-module unittest \
  "$task_project_dir/tools/workbench_backend_entry.py"
