#!/usr/bin/env python3
"""Publish verified Vera packages to the official repository or a private repository."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
from pathlib import Path
import plistlib
import re
import stat
import subprocess
import sys
import tempfile
import uuid


RECEIPT_FIELDS = {
    "product", "version", "build", "source_revision", "signed_mach_o_count",
    "app_notarization_id", "dmg_notarization_id", "app_stapled", "dmg_stapled",
    "gatekeeper_app", "gatekeeper_dmg", "privacy_gate",
}


def run(arguments):
    try:
        return subprocess.run(
            [str(argument) for argument in arguments], check=True,
            capture_output=True, text=True,
        ).stdout.strip()
    except subprocess.CalledProcessError as error:
        tool = Path(str(arguments[0])).name
        raise RuntimeError(f"Verification command {tool} failed (exit {error.returncode})") from None


def _sha256_file(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _hash_files_parallel(paths):
    if len(paths) <= 1:
        return [_sha256_file(path) for path in paths]
    with ThreadPoolExecutor(max_workers=min(4, len(paths))) as executor:
        return list(executor.map(_sha256_file, paths))


def _run_parallel(tasks):
    """Run independent read-only verification tasks in parallel, preserving order and first exception."""
    if len(tasks) <= 1:
        return [task() for task in tasks]
    results = [None] * len(tasks)
    executor = ThreadPoolExecutor(max_workers=len(tasks))
    futures = {executor.submit(task): index for index, task in enumerate(tasks)}
    first_error = None
    try:
        for future in as_completed(futures):
            exc = future.exception()
            if exc is not None:
                if first_error is None:
                    first_error = exc
                    for pending in futures:
                        pending.cancel()
                    break
            else:
                results[futures[future]] = future.result()
    finally:
        executor.shutdown(wait=True, cancel_futures=first_error is not None)
    if first_error is not None:
        raise first_error
    return results


def _input_identity(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Release inputs must be regular files")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _require_unchanged(inputs):
    if any(_input_identity(path) != identity for path, identity in inputs.items()):
        raise RuntimeError("A release input changed during verification")


def release_assets(directory):
    receipt_path = directory / "release-verification.json"
    inputs = {receipt_path: _input_identity(receipt_path)}
    receipt = json.loads(receipt_path.read_text())
    if not isinstance(receipt, dict) or set(receipt) != RECEIPT_FIELDS:
        raise ValueError("The release receipt must contain only the approved verification fields")
    if type(receipt["signed_mach_o_count"]) is not int or receipt["signed_mach_o_count"] < 1:
        raise ValueError("The release receipt must confirm signed executable files")
    if receipt.get("product") != "Vera" or receipt.get("privacy_gate") != "passed":
        raise ValueError("A Vera release with a successful privacy gate is required")
    version = receipt.get("version", "")
    build = receipt.get("build", "")
    revision = receipt.get("source_revision", "")
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("Invalid release version")
    if (not isinstance(build, str) or not re.fullmatch(r"[0-9]+", build)
            or not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision)):
        raise ValueError("Invalid release build or source revision")
    for key in ("app_stapled", "dmg_stapled"):
        if receipt.get(key) is not True:
            raise ValueError("Both notarization tickets must be stapled")
    for key in ("gatekeeper_app", "gatekeeper_dmg"):
        if receipt.get(key) != "accepted":
            raise ValueError("Both Gatekeeper checks must pass")
    for key in ("app_notarization_id", "dmg_notarization_id"):
        value = receipt.get(key)
        try:
            valid_id = isinstance(value, str) and str(uuid.UUID(value)) == value
        except ValueError:
            valid_id = False
        if not valid_id:
            raise ValueError("Both Apple notarization receipts are required")
    prefix = f"Vera-{version}-build{build}-apple-silicon"
    artifacts = [directory / f"{prefix}.{suffix}" for suffix in ("dmg", "zip")]
    checksums = directory / f"{prefix}.SHA256SUMS.txt"
    inputs.update({path: _input_identity(path) for path in [*artifacts, checksums]})
    digests = _hash_files_parallel(artifacts)
    expected = [f"{digest}  {artifact.name}" for artifact, digest in zip(artifacts, digests)]
    if checksums.read_text().splitlines() != expected:
        raise ValueError("The release checksums do not match its two archives")
    _require_unchanged(inputs)
    return receipt, [*artifacts, checksums, receipt_path]


def verify_archived_app(archive, receipt):
    # ZIP member paths and symlinks must pass the in-memory privacy scan
    # before ditto is allowed to materialize anything from this archive.
    archive_input = {archive: _input_identity(archive)}
    project = Path(__file__).resolve().parents[2]
    run([
        sys.executable, project / "tools/release_privacy.py", "--archive", archive,
        "--output", archive.parent / "privacy-before-publish-zip.json",
    ])
    with tempfile.TemporaryDirectory(prefix="vera-release-", suffix=".noindex") as temporary:
        root = Path(temporary)
        _require_unchanged(archive_input)
        run(["ditto", "-x", "-k", archive, root])
        app = root / "真实交互.app"
        if {path.name for path in root.glob("*.app")} != {app.name}:
            raise ValueError("The archive must contain only the Chinese-named Vera app")
        with (app / "Contents/Info.plist").open("rb") as stream:
            info = plistlib.load(stream)
        if (
            info.get("CFBundleName") != "真实交互"
            or info.get("CFBundleDisplayName") != "真实交互"
            or info.get("CFBundleShortVersionString") != receipt["version"]
            or info.get("CFBundleIdentifier") != "com.zsjh.workbench"
            or info.get("CFBundleVersion") != receipt["build"]
            or info.get("ZSJHSourceRevision") != receipt["source_revision"]
        ):
            raise ValueError("The archived app does not match the release receipt")
        run(["codesign", "--verify", "--deep", "--strict", app])
        run(["xcrun", "stapler", "validate", app])
        run(["spctl", "--assess", "--type", "execute", "--verbose=2", app])


def main():
    project = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release-dir", type=Path, required=True)
    parser.add_argument("--repo", required=True, help="Official Vera repository or private owner/repository")
    parser.add_argument("--notes-file", type=Path, required=True)
    arguments = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", arguments.repo):
        parser.error("Expected owner/repository")
    directory = arguments.release_dir.resolve()
    notes = arguments.notes_file.resolve()
    if not notes.is_relative_to(project) or not notes.is_file():
        parser.error("Release notes must be a tracked file inside the source repository")
    run(["git", "-C", project, "ls-files", "--error-unmatch", notes.relative_to(project)])
    if run(["git", "-C", project, "status", "--porcelain"]):
        parser.error("Commit the verified source and release notes before publishing")
    receipt, assets = release_assets(directory)
    verified_inputs = {path: _input_identity(path) for path in [*assets, notes]}
    head = run(["git", "-C", project, "rev-parse", "HEAD"])
    run(["git", "-C", project, "merge-base", "--is-ancestor", receipt["source_revision"], head])
    changed = run([
        "git", "-C", project, "diff", "--name-only", receipt["source_revision"], head,
    ]).splitlines()
    if any(not path.startswith("docs/") for path in changed):
        parser.error("Runtime or packaging source changed after the app was built; rebuild it")
    privacy = [sys.executable, project / "tools/release_privacy.py"]

    # Phase 1: source, DMG and ZIP are independent. Keep each archive's checks in order.
    def verify_dmg_track():
        run(["xcrun", "stapler", "validate", assets[0]])
        run(["spctl", "--assess", "--type", "open", "--context", "context:primary-signature", "--verbose=2", assets[0]])
        run([
            *privacy, "--archive", assets[0],
            "--output", directory / f"privacy-before-publish-{assets[0].suffix[1:]}.json",
        ])

    _run_parallel([
        lambda: run([
            *privacy, "--source-root", project, "--git-ref", "HEAD",
            "--output", directory / "privacy-before-publish-source.json",
        ]),
        verify_dmg_track,
        lambda: verify_archived_app(assets[1], receipt),
    ])
    _require_unchanged(verified_inputs)

    # Phase 2: run read-only remote GitHub checks in parallel before atomic release creation.
    tag = f"v{receipt['version']}-build{receipt['build']}"
    repo_raw, remote_tag_sha, remote_main_sha = _run_parallel([
        lambda: run(["gh", "repo", "view", arguments.repo, "--json", "visibility"]),
        lambda: run(["gh", "api", f"repos/{arguments.repo}/commits/{tag}", "--jq", ".sha"]),
        lambda: run(["gh", "api", f"repos/{arguments.repo}/commits/main", "--jq", ".sha"]),
    ])
    repository = json.loads(repo_raw)
    visibility = repository.get("visibility")
    if visibility != "PRIVATE" and not (visibility == "PUBLIC" and arguments.repo.lower() == "crosswyb/vera"):
        parser.error("Public distribution is limited to the official Vera repository")
    if remote_tag_sha != head or remote_main_sha != head:
        parser.error("Push the verified source and release tag before uploading")

    _require_unchanged(verified_inputs)
    run([
        "gh", "release", "create", tag, "--repo", arguments.repo, "--verify-tag",
        "--title", f"Vera · 真实交互 {receipt['version']} · build {receipt['build']}",
        "--notes-file", notes, *assets,
    ])
    uploaded = json.loads(run([
        "gh", "release", "view", tag, "--repo", arguments.repo, "--json", "assets,url",
    ]))
    remote_assets = {asset["name"]: asset for asset in uploaded["assets"]}
    if set(remote_assets) != {asset.name for asset in assets}:
        raise RuntimeError("The uploaded release asset list does not match its allowlist")
    local_digests = _hash_files_parallel(assets)
    _require_unchanged(verified_inputs)
    for asset, raw_digest in zip(assets, local_digests):
        if remote_assets[asset.name].get("digest") != "sha256:" + raw_digest:
            raise RuntimeError("An uploaded release asset digest does not match")
    (directory / "delivery-verification.json").write_text(
        json.dumps({"tag": tag, "commit": head, "private": visibility == "PRIVATE",
                    "assets": sorted(remote_assets), "server_digests_match": True}, indent=2) + "\n"
    )
    print(f"Published {tag}; four assets verified ({visibility}).")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError) as error:
        # Captured child output can include a local account path or certificate
        # identity. Keep failure output limited to the safe exception category.
        raise SystemExit(f"Release stopped: {error}. No automatic retry.") from None
    except OSError:
        raise SystemExit("Release stopped: required input or command is unavailable. No automatic retry.") from None
