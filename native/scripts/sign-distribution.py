#!/usr/bin/env python3
"""Sign, notarize, staple and verify a fresh copy of the desktop distribution.

Signing identities and notary credentials must already be in a keychain. This
script never reads a private key, imports credentials, or changes the installed
application. Credentials and release binaries stay outside the source tree.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile


MACH_O_MAGICS = {
    bytes.fromhex(value)
    for value in (
        "feedface", "cefaedfe", "feedfacf", "cffaedfe",
        "cafebabe", "bebafeca", "cafebabf", "bfbafeca",
    )
}


def run(arguments):
    subprocess.run([str(value) for value in arguments], check=True)


BUNDLE_SUFFIXES = (".app", ".framework", ".xpc", ".appex", ".plugin", ".bundle")


def positive_int(value):
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return parsed


def collect_mach_o_binaries(app):
    binaries = []
    for path in app.rglob("*"):
        if path.is_symlink():
            if not path.resolve().is_relative_to(app):
                raise RuntimeError(f"App contains an external symlink: {path.relative_to(app)}")
            continue
        if not path.is_file():
            continue
        with path.open("rb") as stream:
            if stream.read(4) in MACH_O_MAGICS:
                binaries.append(path)
    return sorted(binaries, key=lambda path: (-len(path.relative_to(app).parts), path.relative_to(app).as_posix()))


def is_leaf_mach_o(binary, app):
    rel_parts = binary.relative_to(app).parts
    parents = rel_parts[:-1]
    if any(part.endswith(BUNDLE_SUFFIXES) for part in parents):
        return False
    if "Helpers" in parents:
        return False
    if len(rel_parts) >= 2 and rel_parts[0] == "Contents" and rel_parts[1] == "MacOS":
        return False
    return True


def sign_app_bundle(app, signing, entitlements, *, sign_workers=4, runner=run):
    if sign_workers < 1:
        raise ValueError("sign_workers must be >= 1")
    binaries = collect_mach_o_binaries(app)
    leaf_levels = {}
    non_leaf_binaries = []
    for binary in binaries:
        rel_parts = binary.relative_to(app).parts
        if is_leaf_mach_o(binary, app):
            leaf_levels.setdefault(len(rel_parts), []).append(binary)
        else:
            non_leaf_binaries.append(binary)

    # Phase 1: sign leaf Mach-O binaries strictly deepest-first, parallelizing only within each depth level.
    for depth in sorted(leaf_levels.keys(), reverse=True):
        level_binaries = sorted(leaf_levels[depth], key=lambda path: path.relative_to(app).as_posix())
        if sign_workers == 1 or len(level_binaries) == 1:
            for binary in level_binaries:
                runner([*signing, binary])
        else:
            max_workers = min(sign_workers, len(level_binaries))
            executor = ThreadPoolExecutor(max_workers=max_workers)
            futures = [executor.submit(runner, [*signing, binary]) for binary in level_binaries]
            first_error = None
            try:
                for future in as_completed(futures):
                    exc = future.exception()
                    if exc is not None and first_error is None:
                        first_error = exc
                        for pending in futures:
                            pending.cancel()
                        break
            finally:
                executor.shutdown(wait=True, cancel_futures=first_error is not None)
            if first_error is not None:
                raise first_error

    # Phase 2: sign framework/helper/nested-bundle/main Mach-O binaries sequentially, deepest-first (main executable last).
    def non_leaf_sort_key(path):
        rel = path.relative_to(app)
        is_main_executable = len(rel.parts) >= 2 and rel.parts[0] == "Contents" and rel.parts[1] == "MacOS"
        return (1 if is_main_executable else 0, -len(rel.parts), rel.as_posix())

    for binary in sorted(non_leaf_binaries, key=non_leaf_sort_key):
        rel_parts = binary.relative_to(app).parts
        extra = ["--preserve-metadata=identifier"] if "Helpers" in rel_parts else []
        runner([*signing, *extra, binary])

    # Phase 3: sign nested .app helper bundles sequentially, deepest-first.
    for helper in sorted(app.rglob("*.app"), key=lambda path: (-len(path.parts), path.as_posix())):
        runner([*signing, "--entitlements", entitlements, helper])

    # Phase 4: sign the enclosing main .app bundle last.
    runner([*signing, "--entitlements", entitlements, app])
    return len(binaries)


def notarize(artifact, label, arguments, output):
    authentication = ["--keychain-profile", arguments.notary_profile]
    if arguments.keychain:
        authentication += ["--keychain", str(arguments.keychain)]
    print(f"Submitting {label} to Apple notarization", flush=True)
    command = [
        "xcrun", "notarytool", "submit", str(artifact), *authentication,
        "--wait", "--timeout", "20m", "--output-format", "json",
    ]
    completed = subprocess.run(command, capture_output=True, text=True)
    # A profile-based command contains no plaintext Apple account credentials.
    if completed.stderr:
        print(completed.stderr, flush=True)
    try:
        receipt = json.loads(completed.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(f"No JSON receipt for {label}; exit {completed.returncode}") from None
    (output / f"{label}-notarization.json").write_text(
        json.dumps(receipt, ensure_ascii=False, indent=2) + "\n"
    )
    submission = receipt.get("id")
    if submission:
        run([
            "xcrun", "notarytool", "log", submission, *authentication,
            output / f"{label}-notarization-log.json",
        ])
    if completed.returncode or receipt.get("status") != "Accepted":
        raise RuntimeError(
            f"Apple has not accepted {label}: {receipt.get('status', 'unknown')}; "
            f"submission {submission}. Inspect the receipt and log before retrying."
        )
    print(f"Apple accepted {label}: {submission}", flush=True)
    return receipt


def main():
    native = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", type=Path, default=native / "build/真实交互.app")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--identity", required=True, help="Developer ID Application identity or SHA-1")
    parser.add_argument("--keychain", type=Path)
    parser.add_argument("--notary-profile", required=True)
    parser.add_argument(
        "--sign-workers",
        type=positive_int,
        default=4,
        help="Parallel workers for leaf Mach-O signing (1 restores serial signing)",
    )
    arguments = parser.parse_args()
    source = arguments.app.resolve()
    output = arguments.output_dir.resolve()
    with (source / "Contents/Info.plist").open("rb") as stream:
        info = plistlib.load(stream)
    if info.get("CFBundleIdentifier") != "com.zsjh.workbench":
        parser.error("Expected the Vera desktop app bundle")
    if info.get("CFBundleName") != "真实交互" or info.get("CFBundleDisplayName") != "真实交互":
        parser.error("The Vera app must use the Chinese application name")
    if output.exists() and any(output.iterdir()):
        parser.error("Choose an empty output directory; releases are never overwritten")
    output.mkdir(parents=True, exist_ok=True)
    project = native.parent
    build_python = Path(os.environ.get("ZSJH_BUILD_PYTHON", project / ".venv-live/bin/python"))
    if not build_python.is_file():
        build_python = Path(sys.executable)
    privacy_command = [build_python, project / "tools/release_privacy.py"]
    run([
        *privacy_command, "--source-root", project, "--git-ref", "HEAD", "--app", source,
        "--output", output / "privacy-before-signing.json",
    ])
    revision = subprocess.run(
        ["git", "-C", str(project), "rev-parse", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    dirty = subprocess.run(
        ["git", "-C", str(project), "status", "--porcelain"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    if dirty or info.get("ZSJHSourceRevision") != revision:
        parser.error("Commit the source and rebuild the app before signing")
    identity_args = ["security", "find-identity", "-v", "-p", "codesigning"]
    if arguments.keychain:
        identity_args.append(str(arguments.keychain))
    identities = subprocess.run(identity_args, capture_output=True, text=True, check=True).stdout
    if "Developer ID Application:" not in identities or arguments.identity not in identities:
        parser.error("The selected keychain has no matching Developer ID Application identity")

    with tempfile.TemporaryDirectory(prefix="signing-", suffix=".noindex", dir=output) as temporary:
        stage = Path(temporary)
        app = stage / "真实交互.app"
        run(["ditto", source, app])
        signing = ["codesign", "--force", "--sign", arguments.identity, "--options", "runtime", "--timestamp"]
        if arguments.keychain:
            signing += ["--keychain", str(arguments.keychain)]
        signed_mach_o_count = sign_app_bundle(
            app,
            signing,
            native / "Signing.entitlements",
            sign_workers=arguments.sign_workers,
        )
        run(["codesign", "--verify", "--deep", "--strict", app])
        run([*privacy_command, "--app", app, "--output", output / "privacy-signed-app.json"])

        submission_zip = stage / "application-for-notarization.zip"
        run(["ditto", "-c", "-k", "--sequesterRsrc", "--keepParent", app, submission_zip])
        app_receipt = notarize(submission_zip, "app", arguments, output)
        run(["xcrun", "stapler", "staple", app])
        run(["xcrun", "stapler", "validate", app])
        run(["spctl", "--assess", "--type", "execute", "--verbose=2", app])

        run(["/bin/zsh", native / "scripts/package-distribution.sh", app, output])
        name = f"Vera-{info['CFBundleShortVersionString']}-build{info['CFBundleVersion']}-apple-silicon"
        dmg = output / f"{name}.dmg"
        disk_signing = ["codesign", "--force", "--sign", arguments.identity, "--timestamp"]
        if arguments.keychain:
            disk_signing += ["--keychain", str(arguments.keychain)]
        run([*disk_signing, dmg])
        dmg_receipt = notarize(dmg, "dmg", arguments, output)
        run(["xcrun", "stapler", "staple", dmg])
        run(["xcrun", "stapler", "validate", dmg])
        run(["spctl", "--assess", "--type", "open", "--context", "context:primary-signature", "--verbose=2", dmg])
        run(["hdiutil", "verify", "-quiet", dmg])
        for suffix in ("dmg", "zip"):
            run([
                *privacy_command, "--archive", output / f"{name}.{suffix}",
                "--output", output / f"privacy-final-{suffix}.json",
            ])
        checksums = []
        for suffix in ("dmg", "zip"):
            artifact = output / f"{name}.{suffix}"
            with artifact.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            checksums.append(f"{digest}  {artifact.name}")
        (output / f"{name}.SHA256SUMS.txt").write_text("\n".join(checksums) + "\n")
        receipt = {
            "product": "Vera",
            "version": info["CFBundleShortVersionString"],
            "build": info["CFBundleVersion"],
            "source_revision": info.get("ZSJHSourceRevision"),
            "signed_mach_o_count": signed_mach_o_count,
            "app_notarization_id": app_receipt["id"],
            "dmg_notarization_id": dmg_receipt["id"],
            "app_stapled": True,
            "dmg_stapled": True,
            "gatekeeper_app": "accepted",
            "gatekeeper_dmg": "accepted",
            "privacy_gate": "passed",
        }
        (output / "release-verification.json").write_text(
            json.dumps(receipt, ensure_ascii=False, indent=2) + "\n"
        )
        print(json.dumps(receipt, ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    main()
