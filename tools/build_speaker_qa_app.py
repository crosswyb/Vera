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


# These weights are a local, optional laboratory fixture, never a distributable or production model.
PINNED_MODEL = {
    "analytics/coremldata.bin": (243, "86d79d7e9f2bc30200422f9ec4e3e10d341c7cc4683a7a9a57adb1c887154326"),
    "coremldata.bin": (742, "82d59494af55a0183c02bb3e2cd6e16c43c7521a45f26cabf86ce65ef7ce7079"),
    "metadata.json": (6509, "a937f02ffcf0b89fa5d20e209fa98906e08061846dd5419a60d215a641d054d2"),
    "model.mil": (178782, "6c6cd3a0d920100c221284ef78244410e17a07091bc3eb7d22e1f9b2bfed24a3"),
    "weights/weight.bin": (44395136, "565eb30c4d7f5f9fa55451b4fe06ac1e11d64afd9331f833cb56e8cb1edd7519"),
}


PINNED_ENROLLMENT = {'Embedding.mlmodelc': {'analytics/coremldata.bin': (243, '8d6706436639b53830b4dbe8aaf9c9a843f7f582d63e16f3cb8bb7c6ccd58682'),
                        'coremldata.bin': (704, '4a705bac27d151d9642f37609296042a15602a42253039e0921dc9e75da7e004'),
                        'metadata.json': (2818, '1854371eb6b438fb8aeac96afb45c999af7902581c06afdfcd7ff3cb1ce66be5'),
                        'model.mil': (78432, '22fa958aef72a561c21f874a07cbdcd30fdf40ee961c0bc2fb67c119273b46d3'),
                        'weights/weight.bin': (13412288, '99356b2985b8d43880a657024d941d450b38820451ccff903f76ed4e52d1868b')},
 'FBank.mlmodelc': {'analytics/coremldata.bin': (243, '0e8bd3a8b82ac123580989f490e4d9245127c535857630b543311268accc3f0a'),
                    'coremldata.bin': (853, '57ac436bb0671cbb5527a339134d695f752eb77f7a18966b93c6835335595759'),
                    'metadata.json': (3409, '2623785f5d186893b82d01e84aa33a7704ef763c3309e02055f22dc9d871ce9a'),
                    'model.mil': (15667, '27aaeb21569e81bdbe2eef87789f50a37cfea800039bd134448a9417de2f30ed'),
                    'weights/weight.bin': (1776896, '9e83fdd3ea78064b078069e4d9141603c61c47a27fd19e7e3142ff7476f8db36')}}


def verify_model(model,pins=PINNED_MODEL):
    require(model.is_absolute() and model.resolve() == model and model.is_dir(), "Use only a fixed, local model directory")
    top=model.lstat();require(top.st_uid==os.geteuid() and not top.st_mode & 0o022, 'Unowned or writable model directory')
    files = {}
    for p in model.rglob("*"):
        rel = str(p.relative_to(model)); info = p.lstat()
        require(info.st_uid == os.geteuid() and not info.st_mode & 0o022, "Unowned or writable model fixture")
        if rel in ("analytics", "weights") and stat.S_ISDIR(info.st_mode): continue
        require(rel in pins and stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "Unexpected model file")
        length, expected = pins[rel]
        require(info.st_size == length and sha(p) == expected, "Model file differs from the accepted local fixture")
        files[rel] = expected
    require(set(files) == set(pins), "Missing pinned lab model files")
    return files


def verify_enrollment(root,*,copied=False):
    require(root.is_absolute() and root.resolve()==root and root.is_dir(), "Expected explicitly selected local Community-1 graph directory")
    info=root.lstat(); require(info.st_uid==os.geteuid() and not info.st_mode & 0o022, "Unowned or writable graph directory")
    if copied:
        require({p.name for p in root.iterdir()}==set(PINNED_ENROLLMENT), "Unexpected isolated enrollment contents")
    return {part:verify_model(root/part,pins) for part,pins in PINNED_ENROLLMENT.items()}


def build(origin, revision, python, worker_lab=False, model=None, vault_lab=False, enrollment=None, match_lab=False, live_lab=False):
    require(sys.platform == "darwin", "macOS is required")
    require(python.is_absolute() and python.is_file() and os.access(python, os.X_OK), "Pass an absolute local, prepared Python executable")
    require(re.fullmatch("[0-9a-f]{40}", revision), "Pass an exact commit")
    require(not model or worker_lab, "A lab model may only be used with the isolated lab worker")
    require(not enrollment or vault_lab, "Selected enrollment graphs require the explicit isolated vault lab")
    require(not live_lab or match_lab, "Live lab requires the isolated match lab")
    require(not match_lab or vault_lab and enrollment is not None, "Match lab requires the dedicated QA vault and pinned local enrollment graphs")
    if enrollment: verify_enrollment(enrollment)
    if model: verify_model(model)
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
    if vault_lab:
        require("SpeakerQAVaultCoordinator" in native_sources and "VERA_SPEAKER_VAULT_LAB" in native_sources,
                "Candidate lacks the internal QA-only vault coordinator")
        flags+=["-Xswiftc","-DVERA_SPEAKER_VAULT_LAB"]
    if match_lab:
        require("VERA_SPEAKER_MATCH_QA" in native_sources and "match-qa-v1" in native_sources,
                "Candidate lacks the native QA-only match handshake")
        flags+=["-Xswiftc","-DVERA_SPEAKER_MATCH_QA"]
        if live_lab:
            require("VERA_SPEAKER_LIVE_MATCH_QA" in native_sources, "Missing live QA guard")
            flags += ["-Xswiftc", "-DVERA_SPEAKER_LIVE_MATCH_QA"]
    if worker_lab:
        require("SpeakerQACaptureHarness" in native_sources, "Candidate needs the checked-in native capture harness")
        flags += ["-Xswiftc", "-DVERA_SPEAKER_WORKER_LAB"]
    run("/usr/bin/swift", "build", *flags, "--product", "DesktopHost", "--disable-automatic-resolution")
    if worker_lab: run("/usr/bin/swift", "build", *flags, "--product", "SpeakerWorker", "--disable-automatic-resolution")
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
    worker_sha = None
    if worker_lab:
        worker = resources / "qa-tools/SpeakerWorker"; worker.parent.mkdir()
        shutil.copyfile(bin_dir / "SpeakerWorker", worker); worker.chmod(0o700)
        run("/usr/bin/codesign", "--force", "--sign", "-", "--identifier", APP_ID + ".worker", worker)
        run("/usr/bin/codesign", "--verify", "--strict", worker)
        worker_sha = sha(worker)
    if model:
        target = root / "tmp/pinned-speaker.mlmodelc"; target.mkdir(mode=0o700)
        for rel in PINNED_MODEL:
            dst=target / rel; dst.parent.mkdir(mode=0o700, exist_ok=True)
            shutil.copyfile(model / rel,dst); dst.chmod(0o600)
        verify_model(target)
    if enrollment:
        dest=root/"tmp/pinned-enrollment";dest.mkdir(mode=0o700)
        for part,pins in PINNED_ENROLLMENT.items():
            for name in pins:
                leaf=dest/part/name;leaf.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
                shutil.copyfile(enrollment/part/name,leaf);leaf.chmod(0o600)
        verify_enrollment(dest,copied=True)
    run("/usr/bin/codesign", "--force", "--sign", "-", "--identifier", APP_ID, app)
    signing = verify_signing(app)
    scope = ["--state-dir", root / "state", "--env-file", root / "state/workbench.env", "--output-root", root / "meetings"]
    for command in ("init", "fixture"):
        run(adapter, command, *(["--live-fixture" if live_lab else "--match-fixture"] if match_lab and command=="fixture" else []), *scope, env=clean_env(root))
    fixture_info = json.loads((root / "fixture-receipt.json").read_text())
    require(fixture_info.get("revision") == revision, "Fixture receipt does not match the candidate")
    verify_cases(fixture_info,match_lab,live_lab)
    private_write(root / RECEIPT, json.dumps({"revision":revision, "app":APP_NAME, "bundle_id":APP_ID, "build":0,
        "host_sha256":sha(host), "adapter_sha256":sha(adapter), "fixture_sha256":sha(fixture),
        "ui_assets":assets, "signing":signing, "swift_compile_flag":"VERA_SPEAKER_QA", "worker_lab":worker_lab, "worker_sha256":worker_sha, "pinned_local_model":bool(model), "vault_lab":bool(vault_lab),"match_lab":bool(match_lab), "live_lab":bool(live_lab), "pinned_enrollment":bool(enrollment), "qa_only":"Separate synthetic backend, independent state and ad-hoc identity. No real microphone, acoustic evaluation or release signing."},
        indent=2, ensure_ascii=False)+"\n")
    return root


def verify_cases(fixture,match_lab,live_lab=False):
    expected={"review","archived","match_query"} if match_lab else {"review","archived"}
    if live_lab:
        require(match_lab, "Missing match lab")
        expected.add("match_live")
    cases=fixture.get("cases") or {}
    require(isinstance(cases,dict) and set(cases)==expected and
            all(isinstance(v,str) and re.fullmatch("[A-Za-z0-9._:-]{1,160}",v) for v in cases.values()) and
            len(set(cases.values()))==len(expected),"Invalid or undeclared synthetic QA cases")
    if match_lab:
        detail=fixture.get("match_query") or {}
        require(isinstance(detail,dict) and "same" in detail and "other" in detail and detail["same"]!=detail["other"],
                "Missing distinct synthetic archive reference cases")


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
    parser.add_argument("--worker-lab",action="store_true",help="Add only a QA-compiled synthetic capture menu and lab worker")
    parser.add_argument("--pinned-local-model",type=Path,help="Optional existing fixed lab fixture; never downloaded or put inside the app")
    parser.add_argument("--vault-lab",action="store_true",help="Compile the isolated real native selected-sample vault handoff. No release credential or real meeting.")
    parser.add_argument("--pinned-local-enrollment",type=Path,help="Optional existing approved Community-1 graph parent; no download. Copied only under the private QA data root.")
    parser.add_argument("--live-lab", action="store_true", help="Add an isolated digital live input meeting; requires --match-lab.")
    parser.add_argument("--match-lab",action="store_true",help="Dedicated isolated post-meeting comparison only; requires vault-lab, pinned local graphs, a separate third synthetic meeting and the native handshake.")
    args=parser.parse_args()
    try: print(build(args.source,args.commit,args.python,args.worker_lab,args.pinned_local_model,args.vault_lab,args.pinned_local_enrollment,args.match_lab,args.live_lab))
    except (ValueError,OSError,subprocess.CalledProcessError) as e: sys.exit(str(e))
