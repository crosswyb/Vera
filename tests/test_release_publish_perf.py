"""Unit tests for parallel pre-upload verification in publish-release.py and fast probing in probe_desktop_backend.py."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import plistlib
import shlex
import stat
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


def _load_module(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


publisher = _load_module("vera_release_publisher_perf", "native/scripts/publish-release.py")
prober = _load_module("vera_desktop_backend_probe_perf", "native/scripts/probe_desktop_backend.py")


class PublishReleaseParallelTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.directory = self.root / "release"
        self.directory.mkdir()
        self.notes = self.root / "docs/release.md"
        self.notes.parent.mkdir()
        self.notes.write_text("Synthetic release notes. Contact: release@vera.invalid\n", encoding="utf-8")
        self.receipt = {
            "product": "Vera",
            "version": "1.2.3",
            "build": "90",
            "source_revision": "b" * 40,
            "signed_mach_o_count": 3,
            "app_notarization_id": "11111111-1111-4111-8111-111111111111",
            "dmg_notarization_id": "22222222-2222-4222-8222-222222222222",
            "app_stapled": True,
            "dmg_stapled": True,
            "gatekeeper_app": "accepted",
            "gatekeeper_dmg": "accepted",
            "privacy_gate": "passed",
        }
        prefix = "Vera-1.2.3-build90-apple-silicon"
        self.archives = [self.directory / f"{prefix}.{suffix}" for suffix in ("dmg", "zip")]
        for artifact in self.archives:
            artifact.write_bytes((f"Synthetic {artifact.suffix} payload-".encode() * 2048))
        self.checksums = self.directory / f"{prefix}.SHA256SUMS.txt"
        self.checksums.write_text(
            "\n".join(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}" for p in self.archives) + "\n",
            encoding="utf-8",
        )
        self.receipt_path = self.directory / "release-verification.json"
        self.receipt_path.write_text(json.dumps(self.receipt) + "\n", encoding="utf-8")
        self.assets = [*self.archives, self.checksums, self.receipt_path]
        guard = patch.object(publisher.subprocess, "run", side_effect=AssertionError("External command attempted"))
        guard.start()
        self.addCleanup(guard.stop)

    def _argv(self):
        return [
            "publish-release.py",
            "--release-dir", str(self.directory),
            "--repo", "synthetic-owner/synthetic-repo",
            "--notes-file", str(self.notes),
        ]

    def test_hash_workers_overlap_and_return_the_input_order_for_both_phases(self):
        for paths in (self.archives, self.assets):
            ready = threading.Barrier(len(paths), timeout=5)

            def concurrent_digest(path):
                ready.wait()
                return path.name

            with self.subTest(count=len(paths)), patch.object(publisher, "_sha256_file", side_effect=concurrent_digest):
                self.assertEqual(publisher._hash_files_parallel(paths), [path.name for path in paths])

    def test_pre_upload_checks_parallelize_disjoint_tracks_and_serialize_each_archive(self):
        lock = threading.Lock()
        local_ready = threading.Barrier(3, timeout=5)
        remote_ready = threading.Barrier(3, timeout=5)
        active_local = 0
        max_local = 0
        active_remote = 0
        max_remote = 0
        dmg_steps = []
        zip_steps = []
        dmg_active = 0
        max_dmg_overlap = 0
        upload_started_after_remote = []

        def fake_run(arguments):
            nonlocal active_local, max_local, active_remote, max_remote, dmg_active, max_dmg_overlap
            cmd = [str(a) for a in arguments]
            if cmd[0] == "git":
                return self.receipt["source_revision"] if "rev-parse" in cmd else ""

            is_dmg_step = any(arg.endswith(".dmg") for arg in cmd) and cmd[0] in {sys.executable, "xcrun", "spctl"}
            is_local = cmd[0] in {sys.executable, "xcrun", "spctl", "ditto", "codesign"}
            is_remote_read = cmd[:3] == ["gh", "repo", "view"] or cmd[:2] == ["gh", "api"]

            if is_local:
                with lock:
                    active_local += 1
                    max_local = max(max_local, active_local)
                    if is_dmg_step:
                        dmg_active += 1
                        max_dmg_overlap = max(max_dmg_overlap, dmg_active)
                        dmg_steps.append(cmd[0])
                    elif "--source-root" not in cmd:
                        zip_steps.append(cmd[0])
                try:
                    if (is_dmg_step and cmd[0] == "xcrun") or (not is_dmg_step and cmd[0] == sys.executable):
                        local_ready.wait()
                    if cmd[0] == "ditto":
                        self.assertEqual(cmd[-2], str(self.archives[1]))
                        info = Path(cmd[-1]) / "真实交互.app/Contents/Info.plist"
                        info.parent.mkdir(parents=True)
                        info.write_bytes(plistlib.dumps({
                            "CFBundleName": "真实交互",
                            "CFBundleDisplayName": "真实交互",
                            "CFBundleIdentifier": "com.zsjh.workbench",
                            "CFBundleShortVersionString": self.receipt["version"],
                            "CFBundleVersion": self.receipt["build"],
                            "ZSJHSourceRevision": self.receipt["source_revision"],
                        }))
                finally:
                    with lock:
                        active_local -= 1
                        if is_dmg_step:
                            dmg_active -= 1
                return ""

            if is_remote_read:
                with lock:
                    self.assertEqual(active_local, 0)
                    self.assertEqual(zip_steps, [sys.executable, "ditto", "codesign", "xcrun", "spctl"])
                    self.assertEqual(dmg_steps, ["xcrun", "spctl", sys.executable])
                    active_remote += 1
                    max_remote = max(max_remote, active_remote)
                try:
                    remote_ready.wait()
                finally:
                    with lock:
                        active_remote -= 1
                if cmd[:3] == ["gh", "repo", "view"]:
                    return json.dumps({"visibility": "PRIVATE"})
                return self.receipt["source_revision"]

            if cmd[:3] == ["gh", "release", "create"]:
                with lock:
                    upload_started_after_remote.append((active_local, active_remote))
                return ""

            if cmd[:3] == ["gh", "release", "view"]:
                return json.dumps({
                    "assets": [
                        {"name": asset.name, "digest": "sha256:" + hashlib.sha256(asset.read_bytes()).hexdigest()}
                        for asset in self.assets
                    ],
                    "url": "https://releases.vera.invalid/synthetic",
                })
            raise AssertionError(f"Unexpected command: {cmd}")

        with patch.object(publisher, "__file__", str(self.root / "native/scripts/publish-release.py")), \
                patch.object(sys, "argv", self._argv()), \
                patch.object(publisher, "run", side_effect=fake_run), \
                contextlib.redirect_stdout(io.StringIO()):
            publisher.main()

        self.assertEqual(max_local, 3, "Source, DMG and ZIP checks must overlap")
        self.assertEqual(zip_steps, [sys.executable, "ditto", "codesign", "xcrun", "spctl"])
        self.assertEqual(max_dmg_overlap, 1, "DMG checks must stay serialized on the DMG file")
        self.assertEqual(dmg_steps, ["xcrun", "spctl", sys.executable])
        self.assertGreaterEqual(max_remote, 3, "All 3 read-only gh checks should run in parallel")
        self.assertEqual(upload_started_after_remote, [(0, 0)])

    def test_local_verification_failure_blocks_remote_checks_and_upload(self):
        gh_calls = []
        extraction = threading.Event()

        def fake_run(arguments):
            cmd = [str(a) for a in arguments]
            if cmd[0] == "git":
                return self.receipt["source_revision"] if "rev-parse" in cmd else ""
            if cmd[0] == "gh":
                gh_calls.append(cmd)
                return ""
            if cmd[0] == "ditto":
                extraction.set()
                return ""
            if cmd[0] == sys.executable and any(arg.endswith(".zip") for arg in cmd):
                # Reproduce a slow rejection while any independent workers can proceed.
                extraction.wait(0.2)
                raise RuntimeError("Verification command release_privacy.py failed (exit 1)")
            return ""

        with patch.object(publisher, "__file__", str(self.root / "native/scripts/publish-release.py")), \
                patch.object(sys, "argv", self._argv()), \
                patch.object(publisher, "run", side_effect=fake_run):
            with self.assertRaisesRegex(RuntimeError, "release_privacy.py failed"):
                publisher.main()

        self.assertFalse(extraction.is_set(), "ZIP extraction started while privacy verification was pending")
        self.assertEqual(gh_calls, [])

    def test_remote_sha_mismatch_aborts_before_release_create(self):
        gh_creates = []

        def fake_run(arguments):
            cmd = [str(a) for a in arguments]
            if cmd[0] == "git":
                return self.receipt["source_revision"] if "rev-parse" in cmd else ""
            if cmd[:3] == ["gh", "repo", "view"]:
                return json.dumps({"visibility": "PRIVATE"})
            if cmd[:2] == ["gh", "api"]:
                return "c" * 40 if cmd[2].endswith("/main") else self.receipt["source_revision"]
            if cmd[:3] == ["gh", "release", "create"]:
                gh_creates.append(cmd)
                return ""
            return ""

        with patch.object(publisher, "__file__", str(self.root / "native/scripts/publish-release.py")), \
                patch.object(sys, "argv", self._argv()), \
                patch.object(publisher, "run", side_effect=fake_run), \
                patch.object(publisher, "verify_archived_app"), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                publisher.main()
        self.assertEqual(ctx.exception.code, 2)
        self.assertEqual(gh_creates, [])

    def test_replacing_zip_after_local_verification_blocks_upload(self):
        gh_creates = []

        def fake_run(arguments):
            cmd = [str(a) for a in arguments]
            if cmd[0] == "git":
                return self.receipt["source_revision"] if "rev-parse" in cmd else ""
            if cmd[:3] == ["gh", "repo", "view"]:
                self.archives[1].write_bytes(b"unverified replacement")
                return json.dumps({"visibility": "PRIVATE"})
            if cmd[:2] == ["gh", "api"]:
                return self.receipt["source_revision"]
            if cmd[:3] == ["gh", "release", "create"]:
                gh_creates.append(cmd)
                raise AssertionError("changed ZIP reached upload")
            return ""

        with patch.object(publisher, "__file__", str(self.root / "native/scripts/publish-release.py")), \
                patch.object(sys, "argv", self._argv()), \
                patch.object(publisher, "run", side_effect=fake_run), \
                patch.object(publisher, "verify_archived_app"):
            with self.assertRaisesRegex(RuntimeError, "changed"):
                publisher.main()
        self.assertEqual(gh_creates, [])
        self.assertFalse((self.directory / "delivery-verification.json").exists())

    def test_post_upload_digest_or_local_input_change_blocks_delivery_receipt(self):
        def fake_run(arguments):
            cmd = [str(a) for a in arguments]
            if cmd[0] == "git":
                return self.receipt["source_revision"] if "rev-parse" in cmd else ""
            if cmd[:3] == ["gh", "repo", "view"]:
                return json.dumps({"visibility": "PRIVATE"})
            if cmd[:2] == ["gh", "api"]:
                return self.receipt["source_revision"]
            if cmd[:3] == ["gh", "release", "view"]:
                if replace_local:
                    self.archives[1].write_bytes(b"unverified content matching the server")
                return json.dumps({
                    "assets": [
                        {
                            "name": asset.name,
                            "digest": "sha256:" + ("0" * 64 if idx == 0 and not replace_local
                                                  else hashlib.sha256(asset.read_bytes()).hexdigest()),
                        }
                        for idx, asset in enumerate(self.assets)
                    ],
                    "url": "https://releases.vera.invalid/synthetic",
                })
            return ""

        with patch.object(publisher, "__file__", str(self.root / "native/scripts/publish-release.py")), \
                patch.object(sys, "argv", self._argv()), \
                patch.object(publisher, "run", side_effect=fake_run), \
                patch.object(publisher, "verify_archived_app"):
            for replace_local, reason in ((False, "digest does not match"), (True, "changed")):
                with self.subTest(replace_local=replace_local):
                    with self.assertRaisesRegex(RuntimeError, reason):
                        publisher.main()
                    self.assertFalse((self.directory / "delivery-verification.json").exists())


SYNTHETIC_BACKEND_SCRIPT = r"""#!__PYTHON__
import http.server
import json
import os
from pathlib import Path
import signal
import socket
import socketserver
import sys
import threading
import time


def parse_args(argv):
    cmd = argv[1]
    opts = {}
    i = 2
    while i < len(argv):
        if argv[i].startswith("--") and i + 1 < len(argv) and not argv[i + 1].startswith("--"):
            opts[argv[i]] = argv[i + 1]
            i += 2
        else:
            opts[argv[i]] = True
            i += 1
    return cmd, opts


def atomic_write_json(path, payload, mode=None):
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp_path.write_text(json.dumps(payload), encoding="utf-8")
    if mode is not None:
        tmp_path.chmod(mode)
    os.replace(tmp_path, path)


def main():
    cmd, opts = parse_args(sys.argv)
    state_dir = Path(opts["--state-dir"])
    output_root = Path(opts["--output-root"])
    log_path = Path(os.environ["SYNTH_PROBE_LOG"])
    doctor_delay = float(os.environ.get("SYNTH_DOCTOR_DELAY", "0"))
    serve_delay = float(os.environ.get("SYNTH_SERVE_DELAY", "0"))
    demo_delay = float(os.environ.get("SYNTH_DEMO_DELAY", "0.03"))
    fail_doctor_call = int(os.environ.get("SYNTH_FAIL_DOCTOR_CALL", "0"))

    def record(entry):
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")

    if cmd == "init":
        state_dir.mkdir(parents=True, exist_ok=True)
        output_root.mkdir(parents=True, exist_ok=True)
        creds = state_dir / "credentials.json"
        creds.write_text('{"owner_token": "synthetic-owner-token"}\n', encoding="utf-8")
        creds.chmod(0o600)
        atomic_write_json(state_dir / "storage.json", {
            "output_root": str(output_root.resolve()),
            "default_output_root": str(output_root.resolve()),
        })
        record({"event": "init"})
        return

    if cmd == "doctor":
        count_file = state_dir / "doctor_count.txt"
        count = int(count_file.read_text()) + 1 if count_file.exists() else 1
        count_file.write_text(str(count), encoding="utf-8")
        record({"event": "doctor_start", "call": count, "t": time.monotonic()})
        if doctor_delay and count == 1:
            time.sleep(doctor_delay)
        if fail_doctor_call and count == fail_doctor_call:
            sys.exit(2)
        providers_path = state_dir / "providers.json"
        caps = {"model_enabled": False, "search_enabled": False, "audio_enabled": False}
        if providers_path.exists():
            saved = json.loads(providers_path.read_text(encoding="utf-8"))
            caps["model_name"] = saved["model"]["name"]
            caps["search_provider"] = saved["search"]["provider"]
        storage = json.loads((state_dir / "storage.json").read_text(encoding="utf-8"))
        record({"event": "doctor_end", "call": count, "t": time.monotonic()})
        print(json.dumps({
            "tls_context": "ready",
            "filelock_version": "3.20.0",
            "capabilities": caps,
            **storage,
        }))
        return

    if cmd == "serve":
        record({"event": "serve_start", "t": time.monotonic()})
        if serve_delay:
            time.sleep(serve_delay)
        state = {
            "revision": 1,
            "model": {
                "provider": "deepseek",
                "name": "deepseek-v4-pro",
                "base_url": "https://api.deepseek.com",
                "enabled": False,
                "api_key_configured": False,
                "max_tokens": None,
                "token_parameter": "auto",
            },
            "search": {
                "provider": "tavily",
                "base_url": "https://api.tavily.com",
                "enabled": False,
                "use_model_key": False,
                "api_key_configured": False,
                "effective_key_configured": False,
            },
            "profiles": {},
            "output_root": str(output_root.resolve()),
            "meetings": {},
            "next_meeting": 1,
            "lock": threading.Lock(),
        }

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def _send(self, code, body, content_type="application/json"):
                raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _read_json(self):
                length = int(self.headers.get("Content-Length", "0"))
                return json.loads(self.rfile.read(length).decode("utf-8")) if length else {}

            def do_GET(self):
                record({"event": "http", "method": "GET", "path": self.path})
                if self.path == "/workbench":
                    entry = b'<script type="module" src="/static/app/workbench.js"></script>'
                    return self._send(200, b"<html>" + entry + b"x" * 240 + b"</html>", "text/html")
                if self.path == "/static/app/workbench.css":
                    return self._send(200, b"body{}" + b" " * 240, "text/css")
                if self.path == "/static/app/workbench.js":
                    body = b"const routes=['/live/v2/settings/speech','/live/v2/feishu/settings'];" + b" " * 240
                    return self._send(200, body, "application/javascript")
                if self.path == "/live/v2/home":
                    with state["lock"]:
                        meetings = [
                            {"id": m["id"], "title": m["title"], "directory": m["directory"]}
                            for m in state["meetings"].values()
                        ]
                    return self._send(200, {
                        "capabilities": {"model_enabled": False, "search_enabled": False, "audio_enabled": True},
                        "meetings": meetings,
                        "materials": [],
                    })
                if self.path == "/live/v2/settings":
                    with state["lock"]:
                        return self._send(200, {
                            "revision": state["revision"],
                            "editable": True,
                            "model": dict(state["model"]),
                            "search": dict(state["search"]),
                            "model_profiles": list(state["profiles"].values()),
                            "speech": {
                                "live_provider": "apple_local",
                                "file_provider": "apple_local",
                                "providers": {"deepseek": {"destinations": ["file"]}},
                                "verification": {"deepseek": {"file": {"status": "not_tested"}}},
                            },
                        })
                if self.path == "/live/v2/feishu/settings":
                    return self._send(200, {"settings": {"enabled": False}, "jobs": []})
                if self.path == "/live/v2/storage":
                    with state["lock"]:
                        return self._send(200, {"output_root": state["output_root"]})
                if self.path.startswith("/live/v2/meetings/") and self.path.endswith("/snapshot"):
                    mid = self.path.split("/")[4]
                    with state["lock"]:
                        m = state["meetings"][mid]
                        ready = m["demo_ready_at"] is not None and time.monotonic() >= m["demo_ready_at"]
                        if ready and not m["md_written"]:
                            mdir = Path(m["output_root"]) / m["directory"]
                            mdir.mkdir(parents=True, exist_ok=True)
                            (mdir / "01-q.md").write_text(
                                "## 结论摘要\nsynthetic\n## 完整分析\ndetail\n## 关键依据\ncaveat-note\n",
                                encoding="utf-8",
                            )
                            m["md_written"] = True
                        questions = [{
                            "result": {
                                "brief": {"short_answer": "ok", "caveat": "caveat-note", "key_points": ["p1"]}
                            } if ready else None
                        }]
                    return self._send(200, {"questions": questions})
                if self.path.startswith("/live/v2/meetings/") and "/files/" in self.path:
                    parts = self.path.split("/")
                    mid, kind = parts[4], parts[6]
                    fname = "02-全量转录.md" if kind == "transcript" else "03-会议纪要-状态.md"
                    with state["lock"]:
                        m = state["meetings"][mid]
                        fpath = Path(m["output_root"]) / m["directory"] / fname
                    fpath.parent.mkdir(parents=True, exist_ok=True)
                    content = f"# {fname}\nsynthetic content\n"
                    fpath.write_text(content, encoding="utf-8")
                    return self._send(200, {"path": str(fpath), "filename": fname, "content": content})
                if self.path.startswith("/live/v2/meetings/") and self.path.endswith("/deletion"):
                    return self._send(200, {"file_count": 3, "question_count": 1})
                return self._send(404, {"error": "not found"})

            def do_PUT(self):
                record({"event": "http", "method": "PUT", "path": self.path})
                payload = self._read_json()
                if self.path == "/live/v2/settings":
                    with state["lock"]:
                        state["revision"] += 1
                        model_in = dict(payload["model"])
                        api_key = model_in.pop("api_key", None)
                        profile = dict(state["profiles"].get(model_in["name"], {}))
                        configured = bool(api_key) or bool(profile.get("api_key_configured"))
                        saved_model = {**model_in, "api_key_configured": configured}
                        state["model"] = saved_model
                        state["profiles"][saved_model["name"]] = dict(saved_model)
                        search_in = dict(payload["search"])
                        s_key = search_in.pop("api_key", None)
                        state["search"] = {**search_in, "api_key_configured": bool(s_key), "effective_key_configured": bool(s_key)}
                        providers_file = state_dir / "providers.json"
                        atomic_write_json(providers_file, {"model": state["model"], "search": state["search"]}, mode=0o600)
                        return self._send(200, {
                            "revision": state["revision"],
                            "model": dict(state["model"]),
                            "search": dict(state["search"]),
                            "model_profiles": list(state["profiles"].values()),
                        })
                if self.path == "/live/v2/storage":
                    new_root = str(Path(payload["output_root"]).resolve())
                    Path(new_root).mkdir(parents=True, exist_ok=True)
                    with state["lock"]:
                        state["output_root"] = new_root
                    storage = json.loads((state_dir / "storage.json").read_text(encoding="utf-8"))
                    storage["output_root"] = new_root
                    atomic_write_json(state_dir / "storage.json", storage)
                    return self._send(200, {"output_root": new_root})
                return self._send(404, {"error": "not found"})

            def do_POST(self):
                record({"event": "http", "method": "POST", "path": self.path})
                payload = self._read_json()
                if self.path == "/live/v2/meetings":
                    with state["lock"]:
                        mid = f"m{state['next_meeting']}"
                        state["next_meeting"] += 1
                        mdir = f"meeting-{mid}"
                        m = {
                            "id": mid,
                            "title": payload["title"],
                            "output_root": state["output_root"],
                            "directory": mdir,
                            "demo_ready_at": None,
                            "md_written": False,
                        }
                        (Path(m["output_root"]) / mdir).mkdir(parents=True, exist_ok=True)
                        state["meetings"][mid] = m
                    return self._send(200, {"id": mid, "title": m["title"], "output_root": m["output_root"], "directory": mdir})
                if self.path.endswith("/demo"):
                    mid = self.path.split("/")[4]
                    with state["lock"]:
                        state["meetings"][mid]["demo_ready_at"] = time.monotonic() + demo_delay
                    return self._send(200, {"ok": True})
                if self.path.endswith("/controls"):
                    return self._send(200, {"ok": True})
                return self._send(404, {"error": "not found"})

            def do_PATCH(self):
                record({"event": "http", "method": "PATCH", "path": self.path})
                payload = self._read_json()
                mid = self.path.split("/")[4]
                with state["lock"]:
                    m = state["meetings"][mid]
                    m["title"] = payload["title"]
                    return self._send(200, {"id": mid, "title": m["title"], "directory": m["directory"]})

            def do_DELETE(self):
                record({"event": "http", "method": "DELETE", "path": self.path})
                mid = self.path.split("/")[4]
                with state["lock"]:
                    m = state["meetings"].pop(mid)
                import shutil
                shutil.rmtree(Path(m["output_root"]) / m["directory"], ignore_errors=True)
                return self._send(200, {"deleted": True})

        class LoopbackHTTPServer(http.server.ThreadingHTTPServer):
            # Match werkzeug.serving.ThreadedWSGIServer's listen backlog so 6 concurrent
            # initial probe connections do not overflow macOS's default backlog of 5.
            request_queue_size = 128

            def server_bind(self):
                # Avoid macOS reverse-DNS stalls on 1.0.0.127.in-addr.arpa inside HTTPServer.server_bind().
                socketserver.TCPServer.server_bind(self)
                host, port = self.server_address[:2]
                self.server_name = host
                self.server_port = port

        def _forbid_getfqdn(*_args, **_kwargs):
            raise AssertionError("socket.getfqdn must not be called when binding 127.0.0.1")

        socket.getfqdn = _forbid_getfqdn
        server = LoopbackHTTPServer(("127.0.0.1", 0), Handler)
        stop_requested = threading.Event()

        def _stop(_sig, _frame):
            stop_requested.set()
            threading.Thread(target=server.shutdown, daemon=True).start()

        signal.signal(signal.SIGTERM, _stop)
        record({"event": "serve_ready", "t": time.monotonic()})
        ready = {
            "type": "ready",
            "port": server.server_port,
            "owner_token": "synthetic-owner-token",
            "speech_token": "synthetic-speech-token",
        }
        print(json.dumps(ready), flush=True)
        try:
            if not stop_requested.is_set():
                server.serve_forever(poll_interval=0.02)
        finally:
            server.server_close()
            record({"event": "serve_exit", "t": time.monotonic()})


if __name__ == "__main__":
    main()
"""


class ProbeSettingsBundleTests(unittest.TestCase):
    def test_page_mounts_the_checked_module(self):
        page = prober._WorkbenchPage()
        page.feed((ROOT / "templates/workbench.html").read_text(encoding="utf-8"))
        page.close()
        self.assertTrue(page.has_entry)
        stale = prober._WorkbenchPage()
        stale.feed('<!-- <script type="module" src="/static/app/workbench.js"></script> -->')
        stale.close()
        self.assertFalse(stale.has_entry)

    def test_built_settings_routes_are_reachable_from_the_published_entry(self):
        entry = (ROOT / "static/app/workbench.js").read_bytes()
        requests = []

        def read_chunk(path, *, authenticated):
            self.assertFalse(authenticated)
            self.assertRegex(path, r"^/static/app/chunks/[A-Za-z0-9_-]+\.js$")
            requests.append(path)
            return 200, (ROOT / path.lstrip("/")).read_bytes()

        prober._verify_settings_routes(entry, read_chunk)
        self.assertEqual(len(requests), len(set(requests)))
        self.assertTrue(any("/SettingsView-" in path for path in requests))

    def test_uses_only_reachable_chunks_and_checks_their_transitive_imports_once(self):
        entry = b'const hint = "chunks/SettingsView-old.js"; import("./chunks/SettingsView-new.js")'
        modules = {
            "/static/app/chunks/SettingsView-new.js": b'import {s} from "./shared-a.js"; import("../workbench.js")',
            "/static/app/chunks/shared-a.js": b'const paths=["/live/v2/settings/speech","/live/v2/feishu/settings"]',
            "/static/app/chunks/SettingsView-old.js": b'const stale=["/live/v2/settings/speech","/live/v2/feishu/settings"]',
        }
        reads = []

        def read_chunk(path, *, authenticated):
            self.assertFalse(authenticated)
            reads.append(path)
            return 200, modules[path]

        prober._verify_settings_routes(entry, read_chunk)
        self.assertEqual(reads, list(modules)[:2])
        modules["/static/app/chunks/shared-a.js"] = b'export const s = "/live/v2/settings/speech"'
        with self.assertRaises(AssertionError):
            prober._verify_settings_routes(entry, read_chunk)
        self.assertNotIn("/static/app/chunks/SettingsView-old.js", reads)

    def test_broken_nested_import_fails_even_when_both_route_literals_are_present(self):
        entry = b'import("./chunks/SettingsView-new.js")'
        settings = b'const paths=["/live/v2/settings/speech","/live/v2/feishu/settings"]; import "./missing.js"'
        with self.assertRaises(AssertionError):
            prober._verify_settings_routes(
                entry, lambda path, *, authenticated: (404, b"") if path.endswith("/missing.js") else (200, settings),
            )

    def test_legacy_bundle_needs_no_extra_request(self):
        entry = b"const paths = ['/live/v2/settings/speech', '/live/v2/feishu/settings']"
        prober._verify_settings_routes(entry, self.fail)

    def test_missing_settings_chunk_or_missing_route_still_fails(self):
        entry = b'const load = () => import("./chunks/SettingsView-demo.js")'
        for response in ((404, b""), (200, b"const path = '/live/v2/settings/speech'")):
            with self.subTest(status=response[0]), self.assertRaises(AssertionError):
                prober._verify_settings_routes(entry, lambda path, *, authenticated: response)


class ProbeDesktopBackendPerfTests(unittest.TestCase):
    def _make_stub_backend(self, root: Path) -> Path:
        stub = root / "synthetic-backend"
        stub.write_text(SYNTHETIC_BACKEND_SCRIPT.replace("__PYTHON__", sys.executable), encoding="utf-8")
        stub.chmod(stat.S_IRWXU)
        return stub

    def _make_wrapper(self, root: Path, stub: Path, env_patch: dict[str, str], name: str) -> Path:
        wrapper = root / name
        exports = "\n".join(f"export {k}={shlex.quote(v)}" for k, v in env_patch.items())
        wrapper.write_text(
            f"#!/bin/sh\n{exports}\nexec {shlex.quote(sys.executable)} {shlex.quote(str(stub))} \"$@\"\n",
            encoding="utf-8",
        )
        wrapper.chmod(stat.S_IRWXU)
        return wrapper

    def test_probe_fetches_workbench_js_once_overlaps_doctor_and_polls_adaptively(self):
        with TemporaryDirectory(prefix="vera-probe-perf-") as tmp:
            root = Path(tmp).resolve()
            stub = self._make_stub_backend(root)
            log_path = root / "events.jsonl"
            wrapper = self._make_wrapper(
                root,
                stub,
                {
                    "SYNTH_PROBE_LOG": str(log_path),
                    "SYNTH_DOCTOR_DELAY": "0.35",
                    "SYNTH_SERVE_DELAY": "0.35",
                    "SYNTH_DEMO_DELAY": "0.05",
                },
                "wrapped-backend",
            )

            t0 = time.perf_counter()
            result = prober.probe(wrapper, "3.20.0", poll_initial=0.01, poll_max=0.04)
            elapsed = time.perf_counter() - t0

            self.assertTrue(result["passed"])
            self.assertEqual(result["serve_exit"], 0)
            self.assertTrue(result["settings_restart_persistence"])
            self.assertTrue(result["storage_restart_persistence"])

            events = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
            js_gets = [e for e in events if e.get("event") == "http" and e.get("path") == "/static/app/workbench.js"]
            self.assertEqual(len(js_gets), 1, "workbench.js should be fetched once and reused")

            snapshot_gets = [
                e for e in events
                if e.get("event") == "http" and e.get("method") == "GET" and e.get("path", "").endswith("/snapshot")
            ]
            self.assertGreaterEqual(len(snapshot_gets), 1)
            self.assertLessEqual(len(snapshot_gets), 10, "adaptive backoff should bound snapshot poll count")

            # Verify initial doctor genuinely overlapped with serve startup ([doc1_start, doc1_end] ∩ [serve_start, serve_ready] != ∅).
            doc1_start = next(e["t"] for e in events if e.get("event") == "doctor_start" and e.get("call") == 1)
            doc1_end = next(e["t"] for e in events if e.get("event") == "doctor_end" and e.get("call") == 1)
            serve_start = next(e["t"] for e in events if e.get("event") == "serve_start")
            serve_ready = next(e["t"] for e in events if e.get("event") == "serve_ready")
            self.assertLess(serve_start, doc1_end, "serve should start concurrently with initial doctor")
            self.assertLess(doc1_start, serve_ready, "initial doctor should overlap serve startup")
            self.assertLess(abs(serve_start - doc1_start), 0.50, "initial doctor and serve should launch together")
            self.assertLess(elapsed, 6.0)

    def test_probe_fails_closed_and_cleans_serve_when_doctor_fails(self):
        with TemporaryDirectory(prefix="vera-probe-fail-") as tmp:
            root = Path(tmp).resolve()
            stub = self._make_stub_backend(root)
            log_path = root / "events.jsonl"
            wrapper = self._make_wrapper(
                root,
                stub,
                {
                    "SYNTH_PROBE_LOG": str(log_path),
                    "SYNTH_FAIL_DOCTOR_CALL": "1",
                },
                "wrapped-backend-fail",
            )

            with self.assertRaisesRegex(RuntimeError, "doctor failed"):
                prober.probe(wrapper, "3.20.0", poll_initial=0.01, poll_max=0.04)

            events = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
            self.assertTrue(
                any(e.get("event") == "serve_exit" for e in events),
                "serve subprocess must be cleanly terminated when initial doctor fails",
            )
            self.assertEqual(
                [e for e in events if e.get("event") == "http" and e.get("method") == "PUT"],
                [],
                "probe must fail closed before any mutating PUT requests when doctor fails",
            )


if __name__ == "__main__":
    unittest.main()
