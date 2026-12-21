#!/usr/bin/env python3
"""Check or launch one pinned local QA bundle. Never discovers or opens a production app."""
import argparse
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys

from build_speaker_qa_app import APP_ID, APP_NAME, GIT, RECEIPT, build_workspace, check_root, clean_env, private_node, products, require, run, sha, verify_model, verify_enrollment, verify_cases, verify_signing


def check(root):
    revision = check_root(root)
    private_node(root / RECEIPT, 0o600)
    receipt=json.loads((root / RECEIPT).read_text())
    app=root / APP_NAME
    require(app.resolve()==app and app.is_dir(), "QA package must stay inside its original private root")
    info=plistlib.loads((app/"Contents/Info.plist").read_bytes())
    require(info.get("CFBundleIdentifier")==APP_ID and info.get("CFBundleVersion")=="0" and
            info.get("CFBundleExecutable")=="DesktopHost" and info.get("VeraQAWorkspace")==str(root) and
            info.get("ZSJHSourceRevision")==revision and receipt["revision"]==revision and receipt["bundle_id"]==APP_ID,
            "Moved package, build identity or candidate mismatch")
    require(verify_signing(app)==receipt["signing"], "Signing requirement changed")
    host=app/"Contents/MacOS/DesktopHost"
    adapter=app/"Contents/Resources/backend/zsjh-workbench-backend"
    require(sha(host)==receipt["host_sha256"] and sha(adapter)==receipt["adapter_sha256"],"QA executable changed")
    require(not (app/"Contents/Resources/ZSJHAudioHelper.app").exists() and
            not (app/"Contents/Helpers/ZSJHQwenASR").exists(), "A real audio helper is not allowed in this QA package")
    build_root=build_workspace(root)
    private_node(build_root, 0o700, True)
    worker=app/"Contents/Resources/qa-tools/SpeakerWorker"
    model=root/"tmp/pinned-speaker.mlmodelc"
    if receipt.get("worker_lab"):
        require(worker.is_file() and sha(worker)==receipt.get("worker_sha256"), "Synthetic worker changed")
    else: require(not worker.exists(), "Unexpected lab worker")
    if receipt.get("pinned_local_model"):
        private_node(model,0o700,True);verify_model(model)
    else: require(not model.exists(), "Unexpected lab model")
    enrollment=root/"tmp/pinned-enrollment"
    if receipt.get("pinned_enrollment"):
        require(receipt.get("vault_lab") is True, "Unscoped enrollment graphs")
        private_node(enrollment,0o700,True);verify_enrollment(enrollment,copied=True)
    else: require(not os.path.lexists(enrollment), "Unexpected enrollment graph directory")
    src=build_root/"source"
    require(src.resolve()==src and run(GIT,"-C",src,"rev-parse","HEAD",capture=True).stdout.strip()==revision and
            run(GIT,"-C",src,"status","--porcelain","--untracked-files=no",capture=True).stdout=="",
            "Candidate source changed")
    require(sha(src/"tools/speaker_qa_fixture.py")==receipt["fixture_sha256"] and
            products(src/"static/app")==receipt["ui_assets"],"UI or fixture differs from certified output")
    private_node(root/"fixture-receipt.json",0o600)
    fixture=json.loads((root/"fixture-receipt.json").read_text())
    require(fixture.get("revision")==revision,"Missing synthetic fixture")
    match=receipt.get("match_lab") is True
    require(not match or receipt.get("vault_lab") is True and receipt.get("pinned_enrollment") is True,"Unscoped QA match-lab fixture")
    verify_cases(fixture,match,receipt.get("live_lab") is True)
    return host


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("private_root",type=Path)
    parser.add_argument("--launch",action="store_true",help="Without this flag: only verify, do not launch")
    opts=parser.parse_args()
    try:
        executable=check(opts.private_root)
        if opts.launch:
            # Explicit path and isolated environment; never start another similarly named installation.
            process=subprocess.Popen([str(executable)],env=clean_env(opts.private_root),cwd=opts.private_root,
                                     start_new_session=True,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            print("Started isolated QA host PID",process.pid,"(this is not acceptance).")
        else:
            print("Verified QA identity, source, assets and fixture. No app was started.")
    except (ValueError,KeyError,OSError,subprocess.CalledProcessError) as e:
        sys.exit(str(e))
