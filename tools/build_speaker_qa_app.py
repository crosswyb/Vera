#!/usr/bin/env python3
"""Build a local, ad-hoc, synthetic-only acceptance app from one pinned Vera commit.

Never packages an installed app; never calls the distribution, signing or notarization workflow.
The target must already include the native QA guard, test backend adapter and rebuilt product UI.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys

APP_ID = "dev.vera.speaker-qa"
APP_NAME = "Vera 发言人隔离验收.app"
ROOT_MARKER = ".vera-speaker-qa-v1"
RECEIPT = "qa-build.json"
GIT = "/usr/bin/git"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def run(*args, cwd=None, env=None, capture=False):
    return subprocess.run([str(a) for a in args], cwd=cwd, env=env, check=True, text=True,
                          stdout=subprocess.PIPE if capture else None,
                          stderr=subprocess.STDOUT if capture else None)


def sha(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def private_write(path, text):
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "w") as f:
        f.write(text)


def private_node(path, mode, directory=False):
    entry = path.lstat()
    require(entry.st_uid == os.geteuid() and stat.S_IMODE(entry.st_mode) == mode and
            ((stat.S_ISDIR(entry.st_mode) if directory else (stat.S_ISREG(entry.st_mode) and entry.st_nlink == 1))),
            "Not a private QA file or directory: " + path.name)


def check_root(root):
    require(root.parent == Path("/private/tmp") and re.fullmatch(r"vera-speaker-app-qa-[A-Za-z0-9-]{5,64}", root.name)
            and root == root.resolve(), "Only an exact private QA root is allowed")
    for folder in (root, root / "state", root / "meetings", root / "home", root / "tmp"):
        private_node(folder, 0o700, True)
    private_node(root / ROOT_MARKER, 0o600)
    marker = (root / ROOT_MARKER).read_bytes()
    require(re.fullmatch(rb"[a-f0-9]{40}\n", marker), "Expected an exact candidate marker")
    revision = marker[:40].decode("ascii")
    require(not os.path.lexists(root / "state" / "workbench.env"), "Unexpected QA provider or environment file")
    return revision


def build_workspace(root):
    # Do not put source, package-manager aliases or build hardlinks inside the native state boundary.
    check_root(root)
    return root.parent / ("vera-speaker-build-qa-" + root.name.removeprefix("vera-speaker-app-qa-"))


def clean_env(root):
    return {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(root / "home"), "CFFIXED_USER_HOME": str(root / "home"),
            "TMPDIR": str(root / "tmp"), "LANG": "en_US.UTF-8",
            "VERA_WORKBENCH_STATE_DIR": str(root / "state"), "VERA_WORKBENCH_OUTPUT_ROOT": str(root / "meetings")}


def source_at_sha(origin, root, revision):
    require(re.fullmatch("[0-9a-f]{40}", revision), "Provide a full 40-digit candidate commit")
    require(run(GIT, "-C", origin, "rev-parse", revision + "^{commit}", capture=True).stdout.strip() == revision,
            "Requested commit does not exist")
    src = root / "source"
    opts = [GIT, "-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0"]
    run(*opts, "init", "-q", src)
    # Fetch just this commit's tracked tree. No uncommitted files, credentials or unrelated worktrees.
    run(*opts, "-C", src, "fetch", "--quiet", "--depth=1", "--no-tags", "--no-recurse-submodules",
        origin.resolve().as_uri(), revision)
    run(*opts, "-C", src, "checkout", "-q", "--detach", revision)
    return src


def products(folder):
    return {str(p.relative_to(folder)): sha(p) for p in sorted(folder.rglob("*")) if p.is_file()}


def verify_frontend(src, root):
    pnpm = shutil.which("pnpm")
    require(pnpm, "Existing pnpm with offline dependencies is required")
    frontend = src / "frontend"
    run(pnpm, "--dir", frontend, "install", "--offline", "--frozen-lockfile", "--ignore-scripts", "--reporter=silent")
    run(pnpm, "--dir", frontend, "exec", "tsc", "--noEmit")
    generated = root / "checked-frontend"
    run(pnpm, "--dir", frontend, "exec", "vite", "build", "--outDir", generated)
    actual = products(src / "static/app")
    require(actual and actual == products(generated), "Candidate has missing, stale or different built frontend assets")
    return actual


def build(origin, revision, python):
    require(sys.platform == "darwin", "macOS is required")
    require(python.is_absolute() and python.is_file() and os.access(python, os.X_OK), "Pass an absolute local, prepared Python executable")
    require(re.fullmatch("[0-9a-f]{40}", revision), "Pass an exact commit")
    os.umask(0o077)
    root = Path("/private/tmp") / ("vera-speaker-app-qa-" + secrets.token_hex(12))
    root.mkdir(mode=0o700)
    for name in ("state","meetings","home","tmp"):
        (root / name).mkdir(mode=0o700)
    private_write(root / ROOT_MARKER, revision + "\n")
    require(check_root(root) == revision, "Private QA marker mismatch")
    build_root = build_workspace(root)
    build_root.mkdir(mode=0o700)
    private_node(build_root, 0o700, True)
    src = source_at_sha(origin, build_root, revision)
    fixture = src / "tools/speaker_qa_fixture.py"
    require(fixture.is_file(), "Synthetic backend adapter missing from candidate")
    # A fail-closed runtime preflight against the exact host also runs before any backend is seeded.
    guards = list((src / "native/Sources/DesktopHost").glob("*.swift"))
    native_sources = "\n".join(p.read_text() for p in guards)
    require(APP_ID in native_sources and "VERA_SPEAKER_QA" in native_sources and "VeraQAWorkspace" in native_sources and ROOT_MARKER in native_sources,
            "Candidate lacks the checked-in native QA entry guard; refusing to substitute a different host")
    assets = verify_frontend(src, build_root)
    scratch = build_root / "swift-build"
    flags = ["--package-path", src / "native", "--scratch-path", scratch, "-c", "release",
             "-Xswiftc", "-DVERA_SPEAKER_QA"]
    run("/usr/bin/swift", "build", *flags, "--product", "DesktopHost", "--disable-automatic-resolution")
    bin_dir = Path(run("/usr/bin/swift", "build", *flags, "--show-bin-path", capture=True).stdout.strip())
    app = root / APP_NAME
    macos = app / "Contents/MacOS"; resources = app / "Contents/Resources"
    macos.mkdir(parents=True); (resources / "backend").mkdir(parents=True)
    host = macos / "DesktopHost"
    shutil.copyfile(bin_dir / "DesktopHost", host); host.chmod(0o700)
    info = plistlib.loads((src / "native/DesktopInfo.plist").read_bytes())
    for k in ("NSMicrophoneUsageDescription", "NSAudioCaptureUsageDescription", "CFBundleIconFile"):
        info.pop(k, None)
    info.update(CFBundleDisplayName=APP_NAME[:-4], CFBundleName=APP_NAME[:-4], CFBundleIdentifier=APP_ID,
                CFBundleVersion="0", CFBundleShortVersionString="0.0.0", ZSJHSourceRevision=revision, VeraQAWorkspace=str(root))
    (app / "Contents/Info.plist").write_bytes(plistlib.dumps(info))
    # No helper capable of recording audio or launching an external model is included.
    adapter = resources / "backend/zsjh-workbench-backend"
    adapter.write_text("#!/bin/sh\nexec "+shlex.quote(str(python))+" -IB "+shlex.quote(str(fixture))+' "$@"\n')
    adapter.chmod(0o700)
    run("/usr/bin/codesign", "--force", "--sign", "-", "--identifier", APP_ID, app)
    signing = verify_signing(app)
    scope = ["--state-dir", root / "state", "--env-file", root / "state/workbench.env", "--output-root", root / "meetings"]
    for command in ("init", "fixture"):
        run(adapter, command, *scope, env=clean_env(root))
    fixture_info = json.loads((root / "fixture-receipt.json").read_text())
    require(fixture_info.get("revision") == revision, "Fixture receipt does not match the candidate")
    private_write(root / RECEIPT, json.dumps({"revision":revision, "app":APP_NAME, "bundle_id":APP_ID, "build":0,
        "host_sha256":sha(host), "adapter_sha256":sha(adapter), "fixture_sha256":sha(fixture),
        "ui_assets":assets, "signing":signing, "swift_compile_flag":"VERA_SPEAKER_QA", "qa_only":"Separate synthetic backend, independent state and ad-hoc identity. No real microphone, acoustic evaluation or release signing."},
        indent=2, ensure_ascii=False)+"\n")
    return root


def verify_signing(app):
    run("/usr/bin/codesign","--verify","--deep","--strict",app)
    status=run("/usr/bin/codesign","-d","--verbose=4",app,capture=True).stdout
    require("Identifier="+APP_ID+"\n" in status and ("Signature=adhoc" in status or "flags=0x2(adhoc)" in status),
            "Expected only the independent ad-hoc QA signing identity")
    return run("/usr/bin/codesign","-d","-r-",app,capture=True).stdout.split("designated =>")[-1].strip()


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source",type=Path,required=True)
    parser.add_argument("--commit",required=True)
    parser.add_argument("--python",type=Path,required=True,help="Absolute path to a local venv with the Vera backend requirements")
    args=parser.parse_args()
    try: print(build(args.source,args.commit,args.python))
    except (ValueError,OSError,subprocess.CalledProcessError) as e: sys.exit(str(e))
