#!/usr/bin/env python3
"""Verify the frozen local backend without Python on PATH or external requests."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import posixpath
import re
import select
import stat
import subprocess
import tempfile
import time
import urllib.request


class _WorkbenchPage(HTMLParser):
    has_entry = False

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if tag == "script" and attr.get("type") == "module" and attr.get("src") == "/static/app/workbench.js":
            self.has_entry = True


# Vite emits literal ESM imports. A filename in its preload hint table alone
# does not make a chunk reachable, and old files can linger in a build tree.
_JS_IMPORT = re.compile(
    rb"""\b(?:import\s*(?:\(\s*)?|from\s*)["']((?:\.\.?/|/static/app/)[a-zA-Z0-9_./-]+\.js)["']"""
)


def _verify_settings_routes(entry, request):
    """Check the served module graph, reusing the one entry download even across cycles."""
    root = "/static/app/workbench.js"
    seen = {root}
    pending = [(root, entry)]
    missing = {b"/live/v2/settings/speech", b"/live/v2/feishu/settings"}
    while pending:
        parent, script = pending.pop()
        missing = {route for route in missing if route not in script}
        for relative in _JS_IMPORT.findall(script):
            path = posixpath.normpath(posixpath.join(posixpath.dirname(parent), relative.decode("ascii")))
            if path in seen:
                continue
            if not re.fullmatch(r"/static/app/chunks/[a-zA-Z0-9_-]+\.js", path):
                raise AssertionError("Unexpected workbench module location")
            seen.add(path)
            status, body = request(path, authenticated=False)
            if status != 200 or not body.strip() or body.lstrip().startswith(b"<"):
                raise AssertionError(f"Missing workbench module: {path}")
            pending.append((path, body))
    if missing:
        raise AssertionError("Speech or Feishu settings route missing from the served workbench")


def _finish_subprocess(process, label, timeout=30):
    try:
        stdout, _ = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate(timeout=3)
        raise RuntimeError(label + " timed out; private child output intentionally omitted") from None
    if process.returncode:
        raise RuntimeError(label + " failed; private child output intentionally omitted")
    return stdout


def _cleanup_subprocess(process):
    if process is None:
        return
    try:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
    finally:
        if process.stdout is not None:
            process.stdout.close()


def probe(backend, expected_filelock, *, poll_initial=0.015, poll_max=0.10):
    result = {}
    environment = {k: v for k, v in os.environ.items() if k in {"HOME", "USER", "TMPDIR", "LANG", "LC_ALL"}}
    environment["PATH"] = "/usr/bin:/bin"
    with tempfile.TemporaryDirectory(prefix="zsjh-frozen-probe-") as directory:
        root = Path(directory)
        args = ["--state-dir", str(root / "state"), "--env-file", str(root / "absent.env"),
                "--output-root", str(root / "meetings")]
        init_completed = subprocess.run([str(backend), "init", *args], env=environment,
                                        capture_output=True, text=True, timeout=30)
        if init_completed.returncode:
            raise RuntimeError("init failed; private child output intentionally omitted")
        result["init_exit"] = init_completed.returncode
        result["credential_mode"] = oct(stat.S_IMODE((root / "state/credentials.json").stat().st_mode))
        assert result["credential_mode"] == "0o600"

        # Overlap read-only initial doctor check with backend serve boot before any mutation.
        doctor_process = subprocess.Popen(
            [str(backend), "doctor", *args],
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        process = subprocess.Popen(
            [str(backend), "serve", *args, "--port", "0", "--desktop", "--audio"],
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        mid_doctor = None
        try:
            if not select.select([process.stdout], [], [], 30)[0]:
                raise TimeoutError("private backend handshake timeout")
            handshake = json.loads(process.stdout.readline())
            assert handshake["type"] == "ready"
            result["private_handshake"] = "received; tokens not logged"
            base = "http://127.0.0.1:" + str(handshake["port"])
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

            def request(path, body=None, authenticated=True, method=None):
                headers = {"Authorization": "Bearer " + handshake["owner_token"]} if authenticated else {}
                payload = None
                if body is not None:
                    payload = json.dumps(body).encode()
                    headers["Content-Type"] = "application/json"
                with opener.open(urllib.request.Request(base + path, data=payload, headers=headers, method=method), timeout=4) as response:
                    return response.status, response.read()

            # Run the initial read-only checks concurrently and reuse the single workbench.js download.
            initial_specs = [
                ("html", "/workbench", False),
                ("css", "/static/app/workbench.css", False),
                ("js", "/static/app/workbench.js", False),
                ("home", "/live/v2/home", True),
                ("settings", "/live/v2/settings", True),
                ("feishu", "/live/v2/feishu/settings", True),
            ]
            with ThreadPoolExecutor(max_workers=len(initial_specs)) as pool:
                initial_futures = {
                    key: pool.submit(request, path, authenticated=auth)
                    for key, path, auth in initial_specs
                }
                initial_responses = {key: future.result() for key, future in initial_futures.items()}

            # Collect initial read-only doctor result before any state mutation.
            doctor_stdout = _finish_subprocess(doctor_process, "doctor", timeout=30)
            doctor_process = None
            result["doctor_exit"] = 0
            doctor = json.loads(doctor_stdout)
            assert doctor["tls_context"] == "ready"
            result["tls_context"] = doctor["tls_context"]
            if doctor.get("filelock_version") != expected_filelock:
                raise RuntimeError("Frozen filelock does not match the build lock.")
            result["filelock_version"] = doctor["filelock_version"]
            caps = doctor["capabilities"]
            assert not caps["model_enabled"] and not caps["search_enabled"] and not caps["audio_enabled"]

            for kind in ("html", "css", "js"):
                status, data = initial_responses[kind]
                assert status == 200 and len(data) > 200
                result[kind] = {"status": status, "bytes": len(data)}
            page = _WorkbenchPage()
            page.feed(initial_responses["html"][1].decode("utf-8"))
            page.close()
            assert page.has_entry, "Workbench page does not mount the checked module"
            _verify_settings_routes(initial_responses["js"][1], request)

            status, data = initial_responses["home"]
            caps = json.loads(data)["capabilities"]
            assert not caps["model_enabled"] and not caps["search_enabled"] and caps["audio_enabled"]
            result["authenticated_home"] = status
            result["model_enabled"] = caps["model_enabled"]
            result["search_enabled"] = caps["search_enabled"]
            result["audio_api_enabled_without_capture"] = caps["audio_enabled"]

            status, data = initial_responses["settings"]
            settings = json.loads(data)
            assert status == 200 and settings["editable"] and "api_key" not in settings["model"]
            assert settings["model"]["max_tokens"] is None and settings["model"]["token_parameter"] == "auto"
            result["automatic_generation_defaults"] = True
            result["settings_get"] = status
            speech = settings["speech"]
            assert speech["live_provider"] == speech["file_provider"] == "apple_local"
            assert set(speech["providers"]["deepseek"]["destinations"]) == {"file"}
            assert all("api_key" not in provider for provider in speech["providers"].values())
            assert all(receipt["status"] == "not_tested" for kinds in speech["verification"].values()
                       for receipt in kinds.values())
            assert handshake.get("speech_token") and handshake["speech_token"] != handshake["owner_token"]
            result["speech_settings"] = "Apple defaults, cloud services awaiting tests, bundled speech UI, private native token"

            status, data = initial_responses["feishu"]
            sync = json.loads(data)
            assert status == 200 and not sync["settings"]["enabled"] and sync["jobs"] == []
            result["feishu"] = "new workspace starts disabled, settings API and bundled frontend available"

            draft = {"revision": settings["revision"],
                     "model": {k: v for k, v in settings["model"].items() if k != "api_key_configured"},
                     "search": {k: v for k, v in settings["search"].items() if k not in {"api_key_configured", "effective_key_configured"}}}
            draft["model"].update(provider="openai_compatible", name="frozen-provider-fixture", base_url="https://model.fixture.invalid/v1",
                                  enabled=False, api_key="frozen-fixture-only", max_tokens=4200, token_parameter="max_tokens")
            draft["search"].update(provider="tavily", base_url="https://api.tavily.com", enabled=False,
                                   use_model_key=False, api_key="search-fixture-only")
            status, data = request("/live/v2/settings", draft, method="PUT")
            assert status == 200 and b"fixture-only" not in data
            result["settings_save"] = status
            assert stat.S_IMODE((root / "state/providers.json").stat().st_mode) == 0o600

            # Start restart-persistence doctor check while executing provider-independent storage + demo checks.
            mid_doctor = subprocess.Popen(
                [str(backend), "doctor", *args],
                env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )

            status, storage_raw = request("/live/v2/storage")
            storage = json.loads(storage_raw)
            assert status == 200 and storage["output_root"] == str((root / "meetings").resolve())
            first_root, second_root = root / "chosen meetings", root / "next meetings"
            status, storage_put = request("/live/v2/storage", {"output_root": str(first_root)}, method="PUT")
            assert status == 200 and json.loads(storage_put)["output_root"] == str(first_root.resolve())
            status, meeting_raw = request("/live/v2/meetings", {"title": "Frozen local smoke", "data_scope": "synthetic"})
            meeting = json.loads(meeting_raw)
            assert meeting["output_root"] == str(first_root.resolve())
            status, _ = request("/live/v2/meetings/" + meeting["id"] + "/demo", {})
            result["offline_demo"] = status
            deadline = time.monotonic() + 8
            answer = None
            interval = poll_initial
            while time.monotonic() < deadline:
                status, snap_raw = request("/live/v2/meetings/" + meeting["id"] + "/snapshot")
                questions = json.loads(snap_raw)["questions"]
                answer = questions[0].get("result") if questions else None
                if answer:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(interval, remaining))
                interval = min(interval * 1.5, poll_max)
            assert answer, "offline reference answer did not finish"

            # Verify mid-run doctor before mutating settings again for the model profile round-trip.
            mid_stdout = _finish_subprocess(mid_doctor, "doctor", timeout=30)
            mid_doctor = None
            saved_caps = json.loads(mid_stdout)["capabilities"]
            assert saved_caps["model_name"] == "frozen-provider-fixture" and saved_caps["search_provider"] == "tavily"
            assert not saved_caps["model_enabled"] and not saved_caps["search_enabled"]
            result["settings_restart_persistence"] = True

            saved = json.loads(data)
            compatible = next(p for p in saved["model_profiles"] if p["name"] == "frozen-provider-fixture")
            assert compatible["api_key_configured"] and "api_key" not in compatible
            assert compatible["max_tokens"] == 4200 and compatible["token_parameter"] == "max_tokens"
            draft["revision"] = saved["revision"]
            draft["model"].update(provider="deepseek", name="deepseek-v4-pro", base_url="https://api.deepseek.com",
                                  api_key=None, max_tokens=None, token_parameter="auto")
            _, raw = request("/live/v2/settings", draft, method="PUT")
            automatic = json.loads(raw)
            assert automatic["model"]["max_tokens"] is None and automatic["model"]["token_parameter"] == "auto"
            draft["revision"] = automatic["revision"]
            draft["model"] = {k: v for k, v in compatible.items() if k != "api_key_configured"}
            _, raw = request("/live/v2/settings", draft, method="PUT")
            restored = json.loads(raw)["model"]
            assert restored["api_key_configured"] and b"fixture-only" not in raw
            assert restored["max_tokens"] == 4200 and restored["token_parameter"] == "max_tokens"
            result["saved_model_round_trip"] = True
            result["generation_budget_profile_round_trip"] = True

            md_paths = list(first_root.rglob("*.md"))
            result["created_markdown_files"] = len(md_paths)
            assert result["created_markdown_files"] > 0
            assert answer["brief"]["short_answer"] and answer["brief"]["caveat"]
            assert 1 <= len(answer["brief"]["key_points"]) <= 3
            document = None
            for path in md_paths:
                content = path.read_text()
                if "## 结论摘要" in content:
                    document = content
                    break
            assert document is not None
            assert document.index("## 结论摘要") < document.index("## 完整分析") < document.index("## 关键依据")
            assert answer["brief"]["caveat"] in document
            result["structured_brief_and_markdown"] = "short answer, full analysis, caveat, original evidence"

            status, storage_second = request("/live/v2/storage", {"output_root": str(second_root)}, method="PUT")
            assert status == 200 and json.loads(storage_second)["output_root"] == str(second_root.resolve())
            status, _ = request("/live/v2/meetings/" + meeting["id"] + "/controls", {"action": "end"})
            assert status == 200
            result["base_files"] = {}
            with ThreadPoolExecutor(max_workers=2) as pool:
                file_futures = {
                    kind: pool.submit(request, "/live/v2/meetings/" + meeting["id"] + "/files/" + kind)
                    for kind in ("transcript", "summary")
                }
                for kind, future in file_futures.items():
                    status, file_raw = future.result()
                    saved_file = json.loads(file_raw)
                    assert status == 200 and Path(saved_file["path"]).is_file() and saved_file["content"].strip()
                    assert Path(saved_file["path"]).is_relative_to(first_root.resolve())
                    result["base_files"][kind] = saved_file["filename"]
            assert result["base_files"]["transcript"] == "02-全量转录.md"
            # This offline probe has no model. Do not label raw excerpts as an
            # AI summary or claim there is an audio recording without capture.
            assert result["base_files"]["summary"] == "03-会议纪要-状态.md"

            meeting_url = "/live/v2/meetings/" + meeting["id"]
            status, data = request(meeting_url, {"title": "Renamed frozen smoke"}, method="PATCH")
            renamed = json.loads(data)
            assert status == 200 and renamed["title"] == "Renamed frozen smoke"
            assert renamed["directory"] == meeting["directory"]
            status, data = request(meeting_url + "/deletion")
            impact = json.loads(data)
            assert status == 200 and impact["file_count"] > 0 and impact["question_count"] > 0
            directory = first_root / meeting["directory"]
            assert directory.is_dir(), "deletion preview must not remove files"
            status, data = request("/live/v2/meetings", {"title": "Preserved frozen smoke", "data_scope": "synthetic"})
            survivor = json.loads(data)
            assert survivor["output_root"] == str(second_root.resolve())
            status, data = request(meeting_url, {"confirmation": meeting["id"]}, method="DELETE")
            assert status == 200 and json.loads(data)["deleted"] and not directory.exists()
            _, data = request("/live/v2/home")
            home = json.loads(data)
            assert {m["id"] for m in home["meetings"]} == {survivor["id"]}
            assert not home["materials"] and (second_root / survivor["directory"]).is_dir()
            result["meeting_management"] = "rename, read-only deletion preview, owned files and records removed, other meeting preserved"
            result["storage_switch_isolation"] = "old meeting saves/reads/deletes in its bound root; new meeting uses selected root"
        finally:
            _cleanup_subprocess(mid_doctor)
            _cleanup_subprocess(doctor_process)
            _cleanup_subprocess(process)
        result["serve_exit"] = process.returncode
        assert process.returncode == 0
        reopened = subprocess.run([str(backend), "doctor", *args], env=environment, capture_output=True, text=True, timeout=30)
        assert reopened.returncode == 0
        restarted_storage = json.loads(reopened.stdout)
        assert restarted_storage["output_root"] == str(second_root.resolve())
        assert restarted_storage["default_output_root"] == str((root / "meetings").resolve())
        assert (second_root / survivor["directory"]).is_dir()
        result["storage_restart_persistence"] = True
        result["minimal_path"] = environment["PATH"]
        result["passed"] = True
    return result


def main():
    native = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", type=Path, default=native / "build/真实交互.app/Contents/Resources/backend/zsjh-workbench-backend")
    parser.add_argument("--output", type=Path, default=native / "build/desktop-frozen-check.json")
    args = parser.parse_args()
    lock = (native.parent / "requirements-build.lock").read_text(encoding="utf-8")
    expected_filelock, = (line.split("==", 1)[1] for line in lock.splitlines() if line.startswith("filelock=="))
    result = probe(args.backend.resolve(), expected_filelock)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
