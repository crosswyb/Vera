#!/usr/bin/env python3
"""Build a local, ad-hoc, synthetic-only acceptance app from one pinned Vera commit.

Never packages an installed app; never calls the distribution, signing or notarization workflow.
The target must already include the native QA guard, test backend adapter and rebuilt product UI.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import fcntl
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
QA_CACHE_REL = Path("native/.build/qa-app-scratch")
QA_CACHE_SCHEMA = "qa-bin-cache-v1"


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


def copy_file_cow(src, dst, mode=None):
    """Copy one file using APFS copy-on-write when available, falling back to shutil.copyfile."""
    src_path = Path(src)
    dst_path = Path(dst)
    if os.path.lexists(dst_path):
        dst_path.unlink()
    method = "copyfile"
    if sys.platform == "darwin":
        clone = subprocess.run(
            ["/bin/cp", "-c", str(src_path), str(dst_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if clone.returncode == 0:
            method = "cow"
        else:
            if os.path.lexists(dst_path):
                dst_path.unlink()
            shutil.copyfile(src_path, dst_path)
    else:
        shutil.copyfile(src_path, dst_path)
    if mode is not None:
        dst_path.chmod(mode)
    return method


def copy_tree_cow(src, dst, *, dir_mode=None, file_mode=None):
    """Copy an immutable directory tree via APFS cp -cRp, falling back to ditto or shutil.copytree."""
    src_path = Path(src).resolve()
    dst_path = Path(dst)
    if os.path.lexists(dst_path):
        if dst_path.is_dir() and not dst_path.is_symlink():
            shutil.rmtree(dst_path)
        else:
            dst_path.unlink()
    method = "copytree"
    if sys.platform == "darwin":
        clone = subprocess.run(
            ["/bin/cp", "-cRp", str(src_path), str(dst_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if clone.returncode == 0:
            method = "cow"
        else:
            if os.path.lexists(dst_path):
                shutil.rmtree(dst_path, ignore_errors=True)
            fallback = subprocess.run(
                ["/usr/bin/ditto", str(src_path), str(dst_path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if fallback.returncode == 0:
                method = "ditto"
            else:
                if os.path.lexists(dst_path):
                    shutil.rmtree(dst_path, ignore_errors=True)
                shutil.copytree(src_path, dst_path, symlinks=True)
    else:
        shutil.copytree(src_path, dst_path, symlinks=True)
    if dir_mode is not None or file_mode is not None:
        if dir_mode is not None:
            dst_path.chmod(dir_mode)
        for current, dirs, files in os.walk(dst_path, followlinks=False):
            current_path = Path(current)
            if dir_mode is not None:
                for directory in dirs:
                    target = current_path / directory
                    if not target.is_symlink():
                        target.chmod(dir_mode)
            if file_mode is not None:
                for name in files:
                    target = current_path / name
                    if not target.is_symlink():
                        target.chmod(file_mode)
    return method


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
    files = [p for p in sorted(folder.rglob("*")) if p.is_file()]
    if len(files) <= 2:
        return {str(p.relative_to(folder)): sha(p) for p in files}
    with ThreadPoolExecutor(max_workers=min(4, len(files))) as pool:
        digests = list(pool.map(sha, files))
    return {str(p.relative_to(folder)): digest for p, digest in zip(files, digests)}


def verify_frontend(src, root):
    pnpm = shutil.which("pnpm")
    require(pnpm, "Existing pnpm with offline dependencies is required")
    frontend = src / "frontend"
    run(pnpm, "--dir", frontend, "install", "--offline", "--frozen-lockfile", "--ignore-scripts", "--reporter=silent")
    generated = root / "checked-frontend"
    # tsc --noEmit and vite build are both read-only on frontend/src and write to disjoint targets.
    with ThreadPoolExecutor(max_workers=2) as pool:
        tsc_future = pool.submit(run, pnpm, "--dir", frontend, "exec", "tsc", "--noEmit")
        vite_future = pool.submit(run, pnpm, "--dir", frontend, "exec", "vite", "build", "--outDir", generated)
        tsc_future.result()
        vite_future.result()
    with ThreadPoolExecutor(max_workers=2) as pool:
        actual_future = pool.submit(products, src / "static/app")
        generated_future = pool.submit(products, generated)
        actual = actual_future.result()
        built = generated_future.result()
    require(actual and actual == built, "Candidate has missing, stale or different built frontend assets")
    return actual


@contextmanager
def _locked_cache_directory(path, lock):
    """Keep cleanup and SwiftPM writers from replacing a directory in use."""
    require(path.resolve() == path, "Unexpected link in QA cache path")
    private_node(path, 0o700, directory=True)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, lock)
        require(os.path.samestat(os.fstat(fd), path.lstat()), "QA cache directory changed")
        yield fd
    finally:
        os.close(fd)


def qa_cache_root(origin, *, use_cache=True, clean=False):
    """Return a private persistent cache root under gitignored native/.build/qa-app-scratch, or None."""
    if not use_cache or os.environ.get("VERA_NO_QA_CACHE") == "1":
        return None
    origin_resolved = Path(origin).resolve()
    cache_root = origin_resolved / QA_CACHE_REL
    try:
        for parent in (origin_resolved / "native", cache_root.parent):
            if parent == cache_root.parent:
                parent.mkdir(mode=0o700, exist_ok=True)
            entry = parent.lstat()
            if not stat.S_ISDIR(entry.st_mode) or entry.st_uid != os.geteuid() or entry.st_mode & 0o022:
                return None
        cache_root.mkdir(mode=0o700, exist_ok=True)
        with _locked_cache_directory(cache_root, fcntl.LOCK_EX) as fd:
            marker = cache_root / ".vera-qa-cache"
            if not os.path.lexists(marker):
                # Older caches contain only SwiftPM scratch and content-addressed bins.
                if set(os.listdir(fd)) - {"bins", "scratch"}:
                    return None
                private_write(marker, QA_CACHE_SCHEMA + "\n")
            private_node(marker, 0o600)
            if marker.read_bytes() != (QA_CACHE_SCHEMA + "\n").encode():
                return None
            if clean:
                for name in os.listdir(fd):
                    if name == marker.name:
                        continue
                    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode):
                        shutil.rmtree(name, dir_fd=fd)
                    else:
                        os.unlink(name, dir_fd=fd)
    except (OSError, ValueError):
        return None
    return cache_root


def native_build_fingerprint(src, defines, product_names, swift_version):
    """Content-address the native Swift inputs, compile defines, requested products, and toolchain version."""
    native_dir = Path(src) / "native"
    inputs = []
    for name in ("Package.swift", "Package.resolved"):
        candidate = native_dir / name
        if candidate.is_file():
            inputs.append(candidate)
    sources_dir = native_dir / "Sources"
    if sources_dir.is_dir():
        inputs.extend(sorted(p for p in sources_dir.rglob("*") if p.is_file()))
    with ThreadPoolExecutor(max_workers=min(4, max(1, len(inputs)))) as pool:
        digests = list(pool.map(sha, inputs))
    hasher = hashlib.sha256()
    hasher.update(f"{QA_CACHE_SCHEMA}\0{swift_version}\0".encode("utf-8"))
    hasher.update(",".join(sorted(defines)).encode("utf-8") + b"\0")
    hasher.update(",".join(sorted(product_names)).encode("utf-8") + b"\0")
    for path, digest in zip(inputs, digests):
        rel = path.relative_to(native_dir).as_posix()
        hasher.update(f"{rel}\0{digest}\n".encode("utf-8"))
    return hasher.hexdigest()[:32]


def _load_cached_products(cache_entry, product_names):
    """Return {name: Path} if cache_entry has verified private binaries for all product_names, else None."""
    manifest_path = cache_entry / "manifest.json"
    try:
        private_node(cache_entry, 0o700, directory=True)
        private_node(manifest_path, 0o600)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(manifest, dict) or manifest.get("schema") != QA_CACHE_SCHEMA:
        return None
    expected = manifest.get("products")
    if not isinstance(expected, dict):
        return None
    resolved = {}
    for name in product_names:
        expected_sha = expected.get(name)
        binary = cache_entry / name
        try:
            private_node(binary, 0o700)
            if sha(binary) != expected_sha:
                return None
        except (OSError, ValueError):
            return None
        resolved[name] = binary
    return resolved


def _store_cached_products(cache_dir, fingerprint, built_paths):
    """Atomically store compiled binaries into the content-addressed QA binary cache."""
    bins_root = cache_dir / "bins"
    private_node(bins_root, 0o700, directory=True)
    final_dir = bins_root / fingerprint
    require(not final_dir.is_symlink(), "Unexpected link in QA cache entry")
    if final_dir.exists():
        if _load_cached_products(final_dir, list(built_paths)) is not None:
            return
        shutil.rmtree(final_dir, ignore_errors=True)
    staging = bins_root / f".staging-{fingerprint}-{secrets.token_hex(6)}"
    staging.mkdir(mode=0o700)
    try:
        manifest = {"schema": QA_CACHE_SCHEMA, "products": {}}
        for name, src_bin in built_paths.items():
            dst_bin = staging / name
            copy_file_cow(src_bin, dst_bin, mode=0o700)
            manifest["products"][name] = sha(dst_bin)
        private_write(staging / "manifest.json", json.dumps(manifest, indent=2) + "\n")
        try:
            staging.rename(final_dir)
        except OSError:
            shutil.rmtree(staging, ignore_errors=True)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _compile_native_products(src, scratch, defines, product_names):
    flags = ["--package-path", src / "native", "--scratch-path", scratch, "-c", "release"]
    for define in defines:
        flags += ["-Xswiftc", f"-D{define}"]
    for product in product_names:
        run("/usr/bin/swift", "build", *flags, "--product", product, "--disable-automatic-resolution")
    bin_dir = Path(run("/usr/bin/swift", "build", *flags, "--show-bin-path", capture=True).stdout.strip())
    require(bin_dir.resolve().is_relative_to(scratch.resolve()), "SwiftPM output escaped QA scratch")
    return {product: bin_dir / product for product in product_names}


def build_native_products(src, build_root, defines, worker_lab, *, cache_root=None, pin_for_staging=False):
    """Build (or reuse from verified content-addressed cache) DesktopHost and optional SpeakerWorker."""
    product_names = ["DesktopHost", "SpeakerWorker"] if worker_lab else ["DesktopHost"]
    if cache_root is None:
        return _compile_native_products(src, build_root / "swift-build", defines, product_names), False

    with _locked_cache_directory(cache_root, fcntl.LOCK_SH):
        for folder in (cache_root / "bins", cache_root / "scratch"):
            folder.mkdir(mode=0o700, exist_ok=True)
            private_node(folder, 0o700, directory=True)
        swift_version = run("/usr/bin/swift", "--version", capture=True).stdout.strip()
        fingerprint = native_build_fingerprint(src, defines, product_names, swift_version)
        entry = cache_root / "bins" / fingerprint
        profile_key = hashlib.sha256("\n".join(sorted(defines)).encode("utf-8")).hexdigest()[:16]
        scratch = cache_root / "scratch" / profile_key
        scratch.mkdir(mode=0o700, exist_ok=True)
        # A later candidate may reuse this profile as soon as its predecessor
        # finishes compiling, even while the earlier frontend is still building.
        with _locked_cache_directory(scratch, fcntl.LOCK_EX):
            cached = _load_cached_products(entry, product_names)
            hit = cached is not None
            if not hit:
                built = _compile_native_products(src, scratch, defines, product_names)
                _store_cached_products(cache_root, fingerprint, built)
                cached = _load_cached_products(entry, product_names)
                require(cached is not None, "Unable to verify cached QA products")
            if pin_for_staging:
                # A concurrent --clean may run while frontend verification finishes.
                staging = build_root / "pinned-native"
                staging.mkdir(mode=0o700)
                for product, binary in cached.items():
                    copy_file_cow(binary, staging / product, mode=0o700)
                return {product: staging / product for product in product_names}, hit
            return cached, hit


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


def verify_model(model, pins=PINNED_MODEL):
    require(model.is_absolute() and model.resolve() == model and model.is_dir(), "Use only a fixed, local model directory")
    top = model.lstat()
    require(top.st_uid == os.geteuid() and not top.st_mode & 0o022, 'Unowned or writable model directory')
    candidates = []
    for p in model.rglob("*"):
        rel = str(p.relative_to(model))
        info = p.lstat()
        require(info.st_uid == os.geteuid() and not info.st_mode & 0o022, "Unowned or writable model fixture")
        if rel in ("analytics", "weights") and stat.S_ISDIR(info.st_mode):
            continue
        require(rel in pins and stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "Unexpected model file")
        length, expected = pins[rel]
        require(info.st_size == length, "Model file differs from the accepted local fixture")
        candidates.append((rel, p, expected))
    require(len(candidates) == len(pins), "Missing pinned lab model files")
    with ThreadPoolExecutor(max_workers=min(4, max(1, len(candidates)))) as pool:
        digests = list(pool.map(lambda item: sha(item[1]), candidates))
    files = {}
    for (rel, _, expected), actual in zip(candidates, digests):
        require(actual == expected, "Model file differs from the accepted local fixture")
        files[rel] = expected
    require(set(files) == set(pins), "Missing pinned lab model files")
    return files


def verify_enrollment(root, *, copied=False):
    require(root.is_absolute() and root.resolve() == root and root.is_dir(), "Expected explicitly selected local Community-1 graph directory")
    info = root.lstat()
    require(info.st_uid == os.geteuid() and not info.st_mode & 0o022, "Unowned or writable graph directory")
    if copied:
        require({p.name for p in root.iterdir()} == set(PINNED_ENROLLMENT), "Unexpected isolated enrollment contents")
    items = list(PINNED_ENROLLMENT.items())
    with ThreadPoolExecutor(max_workers=len(items)) as pool:
        results = list(pool.map(lambda item: (item[0], verify_model(root / item[0], item[1])), items))
    return dict(results)


def _stage_pinned_model(model, root):
    target = root / "tmp/pinned-speaker.mlmodelc"
    target.mkdir(mode=0o700)
    for rel in PINNED_MODEL:
        dst = target / rel
        dst.parent.mkdir(mode=0o700, exist_ok=True)
        copy_file_cow(model / rel, dst, mode=0o600)
    verify_model(target)


def _stage_pinned_enrollment(enrollment, root):
    dest = root / "tmp/pinned-enrollment"
    dest.mkdir(mode=0o700)
    for part, pins in PINNED_ENROLLMENT.items():
        for name in pins:
            leaf = dest / part / name
            leaf.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            copy_file_cow(enrollment / part / name, leaf, mode=0o600)
    verify_enrollment(dest, copied=True)


def build(origin, revision, python, worker_lab=False, model=None, vault_lab=False, enrollment=None,
          match_lab=False, live_lab=False, *, clean=False, use_cache=True):
    require(sys.platform == "darwin", "macOS is required")
    require(python.is_absolute() and python.is_file() and os.access(python, os.X_OK), "Pass an absolute local, prepared Python executable")
    require(re.fullmatch("[0-9a-f]{40}", revision), "Pass an exact commit")
    require(not model or worker_lab, "A lab model may only be used with the isolated lab worker")
    require(not enrollment or vault_lab, "Selected enrollment graphs require the explicit isolated vault lab")
    require(not live_lab or match_lab, "Live lab requires the isolated match lab")
    require(not match_lab or vault_lab and enrollment is not None, "Match lab requires the dedicated QA vault and pinned local enrollment graphs")
    if enrollment and model:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_enroll = pool.submit(verify_enrollment, enrollment)
            f_model = pool.submit(verify_model, model)
            f_enroll.result()
            f_model.result()
    else:
        if enrollment:
            verify_enrollment(enrollment)
        if model:
            verify_model(model)
    os.umask(0o077)
    root = Path("/private/tmp") / ("vera-speaker-app-qa-" + secrets.token_hex(12))
    root.mkdir(mode=0o700)
    for name in ("state", "meetings", "home", "tmp"):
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
    defines = ["VERA_SPEAKER_QA"]
    if vault_lab:
        require("SpeakerQAVaultCoordinator" in native_sources and "VERA_SPEAKER_VAULT_LAB" in native_sources,
                "Candidate lacks the internal QA-only vault coordinator")
        defines.append("VERA_SPEAKER_VAULT_LAB")
    if match_lab:
        require("VERA_SPEAKER_MATCH_QA" in native_sources and "match-qa-v1" in native_sources,
                "Candidate lacks the native QA-only match handshake")
        defines.append("VERA_SPEAKER_MATCH_QA")
        if live_lab:
            require("VERA_SPEAKER_LIVE_MATCH_QA" in native_sources, "Missing live QA guard")
            defines.append("VERA_SPEAKER_LIVE_MATCH_QA")
    if worker_lab:
        require("SpeakerQACaptureHarness" in native_sources, "Candidate needs the checked-in native capture harness")
        defines.append("VERA_SPEAKER_WORKER_LAB")

    cache_root = qa_cache_root(origin, use_cache=use_cache, clean=clean)
    # Frontend verification and native compilation touch completely disjoint directories.
    with ThreadPoolExecutor(max_workers=2) as pool:
        frontend_future = pool.submit(verify_frontend, src, build_root)
        native_future = pool.submit(
            build_native_products, src, build_root, defines, worker_lab, cache_root=cache_root, pin_for_staging=True
        )
        assets = frontend_future.result()
        built_products, _ = native_future.result()

    app = root / APP_NAME
    macos = app / "Contents/MacOS"
    resources = app / "Contents/Resources"
    macos.mkdir(parents=True)
    (resources / "backend").mkdir(parents=True)
    host = macos / "DesktopHost"
    copy_file_cow(built_products["DesktopHost"], host, mode=0o700)
    info = plistlib.loads((src / "native/DesktopInfo.plist").read_bytes())
    for k in ("NSMicrophoneUsageDescription", "NSAudioCaptureUsageDescription", "CFBundleIconFile"):
        info.pop(k, None)
    info.update(CFBundleDisplayName=APP_NAME[:-4], CFBundleName=APP_NAME[:-4], CFBundleIdentifier=APP_ID,
                CFBundleVersion="0", CFBundleShortVersionString="0.0.0", ZSJHSourceRevision=revision, VeraQAWorkspace=str(root))
    (app / "Contents/Info.plist").write_bytes(plistlib.dumps(info))
    # No helper capable of recording audio or launching an external model is included.
    adapter = resources / "backend/zsjh-workbench-backend"
    adapter.write_text("#!/bin/sh\nexec " + shlex.quote(str(python)) + " -IB " + shlex.quote(str(fixture)) + ' "$@"\n')
    adapter.chmod(0o700)
    worker_sha = None
    if worker_lab:
        worker = resources / "qa-tools/SpeakerWorker"
        worker.parent.mkdir()
        copy_file_cow(built_products["SpeakerWorker"], worker, mode=0o700)
        run("/usr/bin/codesign", "--force", "--sign", "-", "--identifier", APP_ID + ".worker", worker)
        run("/usr/bin/codesign", "--verify", "--strict", worker)
        worker_sha = sha(worker)
    if model and enrollment:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_model = pool.submit(_stage_pinned_model, model, root)
            f_enroll = pool.submit(_stage_pinned_enrollment, enrollment, root)
            f_model.result()
            f_enroll.result()
    else:
        if model:
            _stage_pinned_model(model, root)
        if enrollment:
            _stage_pinned_enrollment(enrollment, root)
    run("/usr/bin/codesign", "--force", "--sign", "-", "--identifier", APP_ID, app)
    signing = verify_signing(app)
    scope = ["--state-dir", root / "state", "--env-file", root / "state/workbench.env", "--output-root", root / "meetings"]
    for command in ("init", "fixture"):
        run(adapter, command, *(["--live-fixture" if live_lab else "--match-fixture"] if match_lab and command == "fixture" else []), *scope, env=clean_env(root))
    fixture_info = json.loads((root / "fixture-receipt.json").read_text())
    require(fixture_info.get("revision") == revision, "Fixture receipt does not match the candidate")
    verify_cases(fixture_info, match_lab, live_lab)
    private_write(root / RECEIPT, json.dumps({"revision": revision, "app": APP_NAME, "bundle_id": APP_ID, "build": 0,
        "host_sha256": sha(host), "adapter_sha256": sha(adapter), "fixture_sha256": sha(fixture),
        "ui_assets": assets, "signing": signing, "swift_compile_flag": "VERA_SPEAKER_QA", "worker_lab": worker_lab, "worker_sha256": worker_sha, "pinned_local_model": bool(model), "vault_lab": bool(vault_lab), "match_lab": bool(match_lab), "live_lab": bool(live_lab), "pinned_enrollment": bool(enrollment), "qa_only": "Separate synthetic backend, independent state and ad-hoc identity. No real microphone, acoustic evaluation or release signing."},
        indent=2, ensure_ascii=False) + "\n")
    return root


def verify_cases(fixture, match_lab, live_lab=False):
    expected = {"review", "archived", "match_query"} if match_lab else {"review", "archived"}
    if live_lab:
        require(match_lab, "Missing match lab")
        expected.add("match_live")
    cases = fixture.get("cases") or {}
    require(isinstance(cases, dict) and set(cases) == expected and
            all(isinstance(v, str) and re.fullmatch("[A-Za-z0-9._:-]{1,160}", v) for v in cases.values()) and
            len(set(cases.values())) == len(expected), "Invalid or undeclared synthetic QA cases")
    if match_lab:
        detail = fixture.get("match_query") or {}
        require(isinstance(detail, dict) and "same" in detail and "other" in detail and detail["same"] != detail["other"],
                "Missing distinct synthetic archive reference cases")


def verify_signing(app):
    run("/usr/bin/codesign", "--verify", "--deep", "--strict", app)
    status = run("/usr/bin/codesign", "-d", "--verbose=4", app, capture=True).stdout
    require("Identifier=" + APP_ID + "\n" in status and ("Signature=adhoc" in status or "flags=0x2(adhoc)" in status),
            "Expected only the independent ad-hoc QA signing identity")
    return run("/usr/bin/codesign", "-d", "-r-", app, capture=True).stdout.split("designated =>")[-1].strip()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--python", type=Path, required=True, help="Absolute path to a local venv with the Vera backend requirements")
    parser.add_argument("--worker-lab", action="store_true", help="Add only a QA-compiled synthetic capture menu and lab worker")
    parser.add_argument("--pinned-local-model", type=Path, help="Optional existing fixed lab fixture; never downloaded or put inside the app")
    parser.add_argument("--vault-lab", action="store_true", help="Compile the isolated real native selected-sample vault handoff. No release credential or real meeting.")
    parser.add_argument("--pinned-local-enrollment", type=Path, help="Optional existing approved Community-1 graph parent; no download. Copied only under the private QA data root.")
    parser.add_argument("--live-lab", action="store_true", help="Add an isolated digital live input meeting; requires --match-lab.")
    parser.add_argument("--match-lab", action="store_true", help="Dedicated isolated post-meeting comparison only; requires vault-lab, pinned local graphs, a separate third synthetic meeting and the native handshake.")
    parser.add_argument("--clean", action="store_true", help="Clear the reusable QA Swift build cache under native/.build/qa-app-scratch before building.")
    parser.add_argument("--no-cache", action="store_true", help="Disable the reusable QA Swift build cache (equivalent to VERA_NO_QA_CACHE=1).")
    args = parser.parse_args()
    try:
        print(build(args.source, args.commit, args.python, args.worker_lab, args.pinned_local_model,
                    args.vault_lab, args.pinned_local_enrollment, args.match_lab, args.live_lab,
                    clean=args.clean, use_cache=not args.no_cache))
    except (ValueError, OSError, subprocess.CalledProcessError) as e:
        sys.exit(str(e))
