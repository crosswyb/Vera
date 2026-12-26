"""V4 W04 Darwin acceptance tests (T04.6): CLI subprocess + Swift DesktopHost opt-out matrix.

Pure-Python reuse tests (T04.1-T04.5) live in tests/test_v4_w04_finished_memory_reuse.py so
Linux shards run them directly while this module focuses on the macOS DesktopHost probe.

All fixtures are 100% synthetic (F08) and isolated in temporary directories with loopback HTTP
receivers. No real workspace, real credentials, or external network is touched.
"""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
from threading import Lock, Thread
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

from live.business_memory import (
    FINISHED_MEMORY_ASK_DISABLE_ENV,
    validate_finished_memory_ask_env,
)
from tests import test_workbench_ask_session as ask
from tests.loopback_http import LoopbackThreadingHTTPServer
from tests.test_v4_w04_finished_memory_reuse import (
    F08_RULE_1,
    F08_RULE_2,
    F08_RULE_3,
)


ROOT = Path(__file__).resolve().parents[1]

_PROBE_HARNESS = """
extension DesktopController {
    @MainActor static func runW04EnvironmentProbe() async -> Int32 {
        let hostEnv = ProcessInfo.processInfo.environment
        let childEnv = Self.makeChildEnvironment(hostEnvironment: hostEnv)
        do {
            let backendEnv = try Self.makeBackendEnvironment(
                hostEnvironment: hostEnv,
                baseEnvironment: childEnv,
                bundleValue: { key in "synthetic-" + key }
            )
            let controller = DesktopController()
            if let initExec = hostEnv["W04_TEST_INIT_EXECUTABLE"], !initExec.isEmpty {
                do {
                    try await controller.runInitialization(
                        URL(fileURLWithPath: initExec),
                        environment: backendEnv
                    )
                    let okPayload: [String: Any] = [
                        "ok": true,
                        "failure_kind": controller.backendFailureKind,
                        "private_state_rejected": controller.privateStateRejected,
                    ]
                    let okData = try JSONSerialization.data(withJSONObject: okPayload, options: [.sortedKeys])
                    FileHandle.standardOutput.write(okData)
                    FileHandle.standardOutput.write(Data("\\n".utf8))
                    return 0
                } catch {
                    let errPayload: [String: Any] = [
                        "ok": false,
                        "error": error.localizedDescription,
                        "failure_kind": controller.backendFailureKind,
                        "private_state_rejected": controller.privateStateRejected,
                    ]
                    let errData = try JSONSerialization.data(withJSONObject: errPayload, options: [.sortedKeys])
                    FileHandle.standardOutput.write(errData)
                    FileHandle.standardOutput.write(Data("\\n".utf8))
                    return 3
                }
            }
            let initProcess = controller.makeInitializationProcess(
                URL(fileURLWithPath: "/usr/bin/true"),
                environment: backendEnv
            )
            let payload: [String: Any] = [
                "ok": true,
                "audio_helper_env": childEnv,
                "backend_env": backendEnv,
                "init_env": initProcess.environment ?? [:],
            ]
            let data = try JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys])
            FileHandle.standardOutput.write(data)
            FileHandle.standardOutput.write(Data("\\n".utf8))
            return 0
        } catch {
            let message = error.localizedDescription
            FileHandle.standardError.write(Data(("ValueError: " + message + "\\n").utf8))
            return 2
        }
    }
}

@main
struct W04DesktopEnvProbeMain {
    static func main() async {
        exit(await DesktopController.runW04EnvironmentProbe())
    }
}
"""


@unittest.skipUnless(sys.platform == "darwin", "macOS Swift DesktopHost probe required")
class W04CliAndDesktopHostOptOutMatrixTests(unittest.TestCase):
    """T04.6: Full CLI subprocess + compiled Swift DesktopHost matrix and AudioHelper environment isolation."""

    @classmethod
    def setUpClass(cls):
        cls._swift_dir = tempfile.TemporaryDirectory(prefix="vera-w04-swift-")
        cls.swift_helper = cls._compile_desktop_host_env_probe(Path(cls._swift_dir.name))

    @classmethod
    def tearDownClass(cls):
        cls._swift_dir.cleanup()

    @staticmethod
    def _compile_desktop_host_env_probe(build_dir: Path) -> Path:
        native_dir = ROOT / "native"
        build_env = os.environ.copy()
        if build_env.get("VERA_NO_SMOKE_CACHE") == "1":
            # Keep both the standalone dylib and its dependent executable
            # private to this class, but alive after the build shell exits.
            build_env.update(VERA_NO_SMOKE_CACHE="0", VERA_SMOKE_CACHE_DIR=str(build_dir / "cache"))
        ac_proc = subprocess.run(
            ["/bin/zsh", str(native_dir / "scripts/_smoke_cache.sh"), "--audiocore-dir"],
            env=build_env,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        if ac_proc.returncode != 0:
            raise RuntimeError(
                f"Failed to resolve cached AudioCore dir:\n{ac_proc.stdout}\n{ac_proc.stderr}"
            )
        ac_dir = Path(ac_proc.stdout.strip().splitlines()[-1]).resolve()
        if not (ac_dir / "libAudioCore.dylib").is_file() or not (ac_dir / "AudioCore.swiftmodule").is_file():
            raise RuntimeError(f"AudioCore cache dir incomplete: {ac_dir}")

        desktop_host_path = native_dir / "Sources/DesktopHost/DesktopHost.swift"
        source = desktop_host_path.read_text(encoding="utf-8")
        marker = "\n@main\nstruct DesktopHostMain {"
        if source.count(marker) != 1:
            raise AssertionError("Expected exact DesktopHostMain entry marker in DesktopHost.swift")
        library_source = source.split(marker)[0]
        probe_source = library_source + "\n" + _PROBE_HARNESS

        desktop_support_paths = [
            native_dir / "Sources/DesktopHost/VeraRelease.swift",
            native_dir / "Sources/DesktopHost/VeraUpdatePackage.swift",
            native_dir / "Sources/DesktopHost/VeraUpdateInstaller.swift",
            native_dir / "Sources/DesktopHost/OriginalSaveStaging.swift",
            native_dir / "Sources/DesktopHost/SpeakerVault.swift",
            native_dir / "Sources/DesktopHost/SpeakerMatcher.swift",
            native_dir / "Sources/DesktopHost/SpeakerLocalCoordinator.swift",
        ]

        swift_ver = subprocess.run(
            ["swiftc", "--version"],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        ).stdout.strip()

        hasher = hashlib.sha256()
        hasher.update(b"desktop-host-env-probe-v2\n")
        hasher.update(swift_ver.encode("utf-8"))
        hasher.update(b"\n")
        hasher.update(ac_dir.name.encode("utf-8"))
        hasher.update(b"\n")
        for path in desktop_support_paths:
            hasher.update(str(path.relative_to(native_dir)).encode("utf-8"))
            hasher.update(b"\0")
            hasher.update(path.read_bytes())
            hasher.update(b"\0")
        hasher.update(b"probe.swift\0")
        hasher.update(probe_source.encode("utf-8"))
        digest = hasher.hexdigest()[:32]

        cache_dir = ac_dir.parent
        cache_dir.mkdir(parents=True, exist_ok=True)
        cached_binary = cache_dir / f"desktop-host-env-probe-{digest}"
        if cached_binary.is_file() and os.access(cached_binary, os.X_OK):
            return cached_binary

        fixture_swift = build_dir / "DesktopHostEnvProbe.swift"
        fixture_swift.write_text(probe_source, encoding="utf-8")
        tmp_binary = cache_dir / f".desktop-host-env-probe-{digest}.{os.getpid()}.tmp"
        cmd = [
            "swiftc",
            "-parse-as-library",
            "-swift-version",
            "5",
            "-target",
            "arm64-apple-macos26.0",
            "-num-threads",
            "3",
            "-I",
            str(ac_dir),
            *(str(p) for p in desktop_support_paths),
            str(fixture_swift),
            "-L",
            str(ac_dir),
            "-lAudioCore",
            "-Xlinker",
            "-rpath",
            "-Xlinker",
            f"@executable_path/{ac_dir.name}",
            "-Xlinker",
            "-rpath",
            "-Xlinker",
            str(ac_dir),
            "-o",
            str(tmp_binary),
        ]
        try:
            completed = subprocess.run(cmd, capture_output=True, text=True, timeout=180, check=False)
            if completed.returncode != 0:
                raise RuntimeError(f"Failed to compile DesktopHost env probe:\n{completed.stderr}")
            os.replace(tmp_binary, cached_binary)
        finally:
            tmp_binary.unlink(missing_ok=True)
        return cached_binary

    def _run_swift_probe(self, extra_env: dict[str, str]):
        base = {
            "HOME": os.environ.get("HOME", "/tmp"),
            "USER": os.environ.get("USER", "synthetic"),
            "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
            "LANG": "zh_CN.UTF-8",
            "UNRELATED_HOST_SECRET": "synthetic-must-not-leak-to-backend-or-helper",
            "VERA_DISABLE_SUMMARY_REGENERATION": "0",
            "VERA_DISABLE_SUMMARY_DIAGNOSTICS": "1",
        }
        base.update(extra_env)
        return subprocess.run([str(self.swift_helper)], env=base, capture_output=True, text=True, timeout=15)

    def _prepare_workspace_with_card(self, state_dir: Path, output_root: Path, receiver_port: int) -> str:
        """Initialize an isolated workspace and seed one ready F08 rule card + recipient B consent."""
        env = {
            "HOME": str(state_dir.parent),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "TMPDIR": str(state_dir.parent),
        }
        init_res = subprocess.run(
            [
                sys.executable,
                "-m",
                "live.workbench_cli",
                "init",
                "--state-dir",
                str(state_dir),
                "--output-root",
                str(output_root),
                "--env-file",
                str(state_dir / "absent.env"),
            ],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(init_res.returncode, 0, init_res.stderr)
        creds = json.loads((state_dir / "credentials.json").read_text(encoding="utf-8"))
        owner_token = next(m["token"] for m in creds["members"] if m["role"] == "owner")

        # Seed 4 valid synthetic F08 cards (including exact 400-char rule & 120-char scope boundary)
        # directly through the real app APIs in-process before launching the isolated CLI/Desktop backend.
        from live_api import create_app

        with patch.dict(
            os.environ,
            {
                "ZSJH_ALLOW_LOOPBACK_PROVIDER": "true",
                "ZSJH_WB_MODEL_APPROVED": "true",
                "ZSJH_WB_MODEL_REQUEST_LIMIT": "unlimited",
                "ZSJH_LIVE_MODEL_USAGE_DB": str(state_dir / "model-usage.sqlite3"),
            },
            clear=False,
        ):
            app = create_app(
                state_dir / "workbench.sqlite3",
                {
                    "WORKBENCH_ROOT": output_root,
                    "WORKBENCH_SETTINGS_PATH": state_dir / "providers.json",
                },
            )
            wb = app.extensions["workbench"]
            try:
                owner = wb.store.authenticate(owner_token)
                client = app.test_client()
                headers = {"Authorization": f"Bearer {owner_token}"}
                cur_settings = client.get("/live/v2/settings", headers=headers).get_json()
                put_payload = {
                    "revision": cur_settings["revision"],
                    "model": {
                        "provider": "openai_compatible",
                        "name": "loopback-b",
                        "base_url": f"http://127.0.0.1:{receiver_port}",
                        "api_key": "synthetic-loopback-key",
                        "enabled": True,
                        "thinking": "disabled",
                        "max_tokens": None,
                        "token_parameter": "auto",
                    },
                    "search": {
                        **{
                            k: v
                            for k, v in cur_settings["search"].items()
                            if k not in {"api_key_configured", "effective_key_configured"}
                        },
                        "use_model_key": False,
                        "enabled": False,
                    },
                }
                put_res = client.put("/live/v2/settings", headers=headers, json=put_payload)
                self.assertEqual(put_res.status_code, 200, put_res.get_json())
                rid = wb.meeting_ask.current_recipient()["recipient_id"]

                # Exact 400-char rule and 120-char scope card + 3 more F08 cards (total 4 eligible -> capped at 3).
                exact_scope = "青岚样机核验条件" + ("丙" * 112)
                self.assertEqual(len(exact_scope), 120)
                exact_rule_prefix = f"{exact_scope}：青岚样机交付核验须附复核单"
                exact_rule = exact_rule_prefix + ("丁" * (400 - len(exact_rule_prefix)))
                self.assertEqual(len(exact_rule), 400)

                for idx, (rule_text, scope_text) in enumerate(
                    [
                        (exact_rule, exact_scope),
                        (F08_RULE_1, ""),
                        (F08_RULE_2, ""),
                        (F08_RULE_3, ""),
                    ],
                    1,
                ):
                    wb.business_memory.edit(
                        owner,
                        {
                            "kind": "rule",
                            "subject": "青岚样机",
                            "key": f"核验规则{idx}",
                            "scope": scope_text,
                            "text": rule_text,
                            "aliases": [],
                            "effective_on": "2026-12-01",
                            "pinned": idx <= 2,
                        },
                    )
                consent_res = client.put(
                    "/live/v2/settings/business-memory",
                    headers=headers,
                    json={"recipient_id": rid, "enabled": True, "artifact_contract": 1},
                )
                self.assertEqual(consent_res.status_code, 200, consent_res.get_json())
            finally:
                wb.store.close()
        return owner_token

    def _probe_running_server(self, port: int, owner_token: str, question: str):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def req(method, path, body=None):
            headers = {"Authorization": f"Bearer {owner_token}"}
            data = None
            if body is not None:
                data = json.dumps(body).encode("utf-8")
                headers["Content-Type"] = "application/json"
            request = urllib.request.Request(
                f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method
            )
            try:
                with opener.open(request, timeout=8) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as err:
                return err.code, json.loads(err.read().decode("utf-8"))

        st_mem, mem_settings = req("GET", "/live/v2/settings/business-memory")
        self.assertEqual(st_mem, 200)
        st_sid, session_body = req("POST", "/live/v2/ask/session", {})
        self.assertEqual(st_sid, 201)
        st_ask, ask_body = req(
            "POST",
            "/live/v2/ask",
            {"session_id": session_body["session_id"], "question": question},
        )
        self.assertEqual(st_ask, 200, ask_body)
        return mem_settings, ask_body

    def test_loopback_wsgi_server_bind_skips_reverse_dns(self):
        """Loopback WSGI server bind must never block on socket.getfqdn reverse DNS lookups."""
        from live.workbench_cli import make_loopback_server

        def _forbid_getfqdn(*_args, **_kwargs):
            raise AssertionError("socket.getfqdn must not be called when binding 127.0.0.1")

        def _noop_wsgi(_environ, start_response):
            start_response("200 OK", [("Content-Type", "text/plain")])
            return [b"ok"]

        with patch.object(socket, "getfqdn", side_effect=_forbid_getfqdn):
            server = make_loopback_server(0, _noop_wsgi)
            try:
                self.assertEqual(server.server_name, "127.0.0.1")
                self.assertGreater(server.server_port, 0)
            finally:
                server.server_close()

    def test_t04_6_unit_validator_and_swift_audio_helper_isolation(self):
        """Verify AudioHelper never receives VERA_DISABLE_FINISHED_MEMORY_ASK and existing whitelist is not widened."""
        self.assertFalse(validate_finished_memory_ask_env({}))
        self.assertFalse(validate_finished_memory_ask_env({FINISHED_MEMORY_ASK_DISABLE_ENV: "0"}))
        self.assertTrue(validate_finished_memory_ask_env({FINISHED_MEMORY_ASK_DISABLE_ENV: "1"}))
        for bad in ("", " ", "true", "false", "2", "yes", "01", "1 "):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_finished_memory_ask_env({FINISHED_MEMORY_ASK_DISABLE_ENV: bad})

        for host_val in (None, "0", "1"):
            extra = {} if host_val is None else {FINISHED_MEMORY_ASK_DISABLE_ENV: host_val}
            proc = self._run_swift_probe(extra)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            parsed = json.loads(proc.stdout)
            helper_env = parsed["audio_helper_env"]
            backend_env = parsed["backend_env"]

            # AudioHelper NEVER receives VERA_DISABLE_FINISHED_MEMORY_ASK or any opt-out / runtime / secret keys.
            self.assertNotIn(FINISHED_MEMORY_ASK_DISABLE_ENV, helper_env)
            self.assertNotIn("VERA_DISABLE_SUMMARY_DIAGNOSTICS", helper_env)
            self.assertNotIn("VERA_DISABLE_SUMMARY_REGENERATION", helper_env)
            self.assertNotIn("UNRELATED_HOST_SECRET", helper_env)
            self.assertNotIn("UNRELATED_HOST_SECRET", backend_env)

            # Existing whitelist is NOT widened: VERA_DISABLE_SUMMARY_REGENERATION="0" is NOT forwarded,
            # while VERA_DISABLE_SUMMARY_DIAGNOSTICS="1" IS forwarded.
            self.assertNotIn("VERA_DISABLE_SUMMARY_REGENERATION", backend_env)
            self.assertEqual(backend_env.get("VERA_DISABLE_SUMMARY_DIAGNOSTICS"), "1")

            if host_val is None:
                self.assertNotIn(FINISHED_MEMORY_ASK_DISABLE_ENV, backend_env)
                self.assertNotIn(FINISHED_MEMORY_ASK_DISABLE_ENV, parsed["init_env"])
            else:
                self.assertEqual(backend_env.get(FINISHED_MEMORY_ASK_DISABLE_ENV), host_val)
                self.assertEqual(parsed["init_env"].get(FINISHED_MEMORY_ASK_DISABLE_ENV), host_val)

        for invalid_val in ("true", "2", "yes", " ", ""):
            with self.subTest(desktop_invalid=invalid_val):
                proc = self._run_swift_probe({FINISHED_MEMORY_ASK_DISABLE_ENV: invalid_val})
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("VERA_DISABLE_FINISHED_MEMORY_ASK", proc.stderr)

    def test_t04_6_full_matrix_across_cli_and_desktop_host(self):
        """T04.6 full matrix across both CLI and DesktopHost environment construction against loopback receiver B."""
        calls_lock = Lock()
        calls_by_question: dict[str, list[dict]] = {}

        receiver = LoopbackThreadingHTTPServer(("127.0.0.1", 0), ask.CaptureModel)
        self.addCleanup(receiver.server_close)
        self.addCleanup(receiver.shutdown)
        receiver.calls, receiver.payloads = [], []

        def _record_call(prompt):
            q_text = prompt.get("question", "")
            with calls_lock:
                calls_by_question.setdefault(q_text, []).append(prompt)
            return {"card_ids": [1, 2]}

        receiver.on_call = _record_call
        Thread(target=receiver.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

        with tempfile.TemporaryDirectory(prefix="vera-t046-") as temp_root:
            root = Path(temp_root)
            template_state = root / "template-state"
            template_out = root / "template-meetings"
            owner_token = self._prepare_workspace_with_card(template_state, template_out, receiver.server_port)
            base_question = "青岚样机核验条件" + ("丙" * 112) + "下交付核验有什么规定？"

            valid_cases = [
                # (host_or_cli_env, file_value, expect_disabled)
                ("1", "0", True),
                ("1", None, True),
                ("0", "1", False),
                ("0", None, False),
                (None, "1", True),
                (None, "0", False),
                (None, None, False),
            ]
            matrix = [
                (idx, launcher, env_val, file_val, expect_disabled)
                for idx, (launcher, (env_val, file_val, expect_disabled)) in enumerate(
                    ((launcher, case) for launcher in ("cli", "desktop_host") for case in valid_cases),
                    1,
                )
            ]

            def run_valid_case(item):
                idx, launcher, env_val, file_val, expect_disabled = item
                case_root = root / f"case-{idx}"
                case_state = case_root / "state"
                case_out = case_root / "meetings"
                shutil.copytree(template_state, case_state)
                shutil.copytree(template_out, case_out)
                os.chmod(case_state, 0o700)
                os.chmod(case_out, 0o700)
                case_env_file = case_state / "workbench.env"
                if file_val is not None:
                    case_env_file.write_text(
                        f"{FINISHED_MEMORY_ASK_DISABLE_ENV}={file_val}\n",
                        encoding="utf-8",
                    )
                    case_env_file.chmod(0o600)

                if launcher == "desktop_host":
                    extra = {
                        "VERA_WORKBENCH_STATE_DIR": str(case_state),
                        "VERA_WORKBENCH_OUTPUT_ROOT": str(case_out),
                    }
                    if env_val is not None:
                        extra[FINISHED_MEMORY_ASK_DISABLE_ENV] = env_val
                    probe = self._run_swift_probe(extra)
                    if probe.returncode != 0:
                        raise AssertionError(f"swift probe failed: {probe.stderr}")
                    parsed = json.loads(probe.stdout)
                    if FINISHED_MEMORY_ASK_DISABLE_ENV in parsed["audio_helper_env"]:
                        raise AssertionError("AudioHelper env leaked VERA_DISABLE_FINISHED_MEMORY_ASK")
                    child_env = dict(parsed["backend_env"])
                else:
                    child_env = {
                        "HOME": str(case_root),
                        "PATH": "/usr/bin:/bin",
                        "TMPDIR": str(case_root),
                    }
                    if env_val is not None:
                        child_env[FINISHED_MEMORY_ASK_DISABLE_ENV] = env_val
                child_env["ZSJH_ALLOW_LOOPBACK_PROVIDER"] = "true"
                child_env["ZSJH_WB_MODEL_APPROVED"] = "true"

                case_question = f"{base_question}（用例{idx}）"
                proc = subprocess.Popen(
                    [
                        sys.executable,
                        "-X",
                        "faulthandler",
                        "-m",
                        "live.workbench_cli",
                        "serve",
                        "--state-dir",
                        str(case_state),
                        "--env-file",
                        str(case_env_file),
                        "--output-root",
                        str(case_out),
                        "--port",
                        "0",
                        "--desktop",
                    ],
                    cwd=str(ROOT),
                    env=child_env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                try:
                    ready = select.select([proc.stdout], [], [], 20)[0]
                    if not ready:
                        if proc.poll() is None:
                            proc.send_signal(signal.SIGABRT)
                        try:
                            out, err = proc.communicate(timeout=5)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            out, err = proc.communicate(timeout=5)
                        raise AssertionError(
                            f"serve handshake timeout (rc={proc.returncode}, stdout={out[-400:]!r}):\n{err[-2000:]}"
                        )
                    line = proc.stdout.readline()
                    if not line:
                        _, err = proc.communicate(timeout=5)
                        raise AssertionError(f"serve exited before ready (rc={proc.returncode}):\n{err[-2000:]}")
                    handshake = json.loads(line)
                    mem_settings, ask_body = self._probe_running_server(
                        handshake["port"], owner_token, case_question
                    )
                    with calls_lock:
                        case_calls = list(calls_by_question.get(case_question, ()))
                    return item, handshake, mem_settings, ask_body, case_calls
                finally:
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)
                    if proc.stdout:
                        proc.stdout.close()
                    if proc.stderr:
                        proc.stderr.close()

            with ThreadPoolExecutor(max_workers=3) as pool:
                results = list(pool.map(run_valid_case, matrix))

            for item, handshake, mem_settings, ask_body, case_calls in results:
                _, launcher, env_val, file_val, expect_disabled = item
                with self.subTest(launcher=launcher, env_val=env_val, file_val=file_val):
                    self.assertEqual(handshake["type"], "ready")
                    if expect_disabled:
                        self.assertFalse(mem_settings["artifact_ask_available"])
                        self.assertEqual(len(case_calls), 0)
                        self.assertNotEqual(ask_body["status"], "answered")
                    else:
                        self.assertTrue(mem_settings["artifact_ask_available"])
                        self.assertEqual(len(case_calls), 1)
                        cards = case_calls[0]["cards"]
                        self.assertEqual(len(cards), 3)
                        self.assertTrue(any(len(c["rule"]) == 400 and len(c["scope"]) == 120 for c in cards))
                        self.assertTrue(all(len(c["rule"]) <= 400 and len(c["scope"]) <= 120 for c in cards))
                        self.assertEqual(ask_body["status"], "answered")

            # First-boot initialization regression: when credentials.json does not exist yet and
            # workbench.env contains a malformed value (e.g. 'true'), explicit DesktopHost/CLI '0' or '1'
            # passed to `init` via backendEnvironment MUST override workbench.env and succeed!
            for explicit_override in ("0", "1"):
                with self.subTest(first_boot_init_override=explicit_override):
                    fresh_state = root / f"fresh-init-{explicit_override}"
                    fresh_state.mkdir(mode=0o700)
                    fresh_env_file = fresh_state / "workbench.env"
                    fresh_env_file.write_text(
                        f"{FINISHED_MEMORY_ASK_DISABLE_ENV}=true\n",
                        encoding="utf-8",
                    )
                    fresh_env_file.chmod(0o600)
                    probe = self._run_swift_probe(
                        {
                            "VERA_WORKBENCH_STATE_DIR": str(fresh_state),
                            FINISHED_MEMORY_ASK_DISABLE_ENV: explicit_override,
                        }
                    )
                    self.assertEqual(probe.returncode, 0, probe.stderr)
                    parsed_probe = json.loads(probe.stdout)
                    self.assertNotIn(FINISHED_MEMORY_ASK_DISABLE_ENV, parsed_probe["audio_helper_env"])
                    init_env = dict(parsed_probe["init_env"])
                    self.assertEqual(init_env.get(FINISHED_MEMORY_ASK_DISABLE_ENV), explicit_override)
                    init_proc = subprocess.run(
                        [
                            sys.executable,
                            "-m",
                            "live.workbench_cli",
                            "init",
                            "--state-dir",
                            str(fresh_state),
                            "--env-file",
                            str(fresh_env_file),
                            "--output-root",
                            str(root / f"fresh-out-{explicit_override}"),
                        ],
                        cwd=str(ROOT),
                        env=init_env,
                        capture_output=True,
                        text=True,
                        timeout=20,
                        check=False,
                    )
                    self.assertEqual(init_proc.returncode, 0, init_proc.stderr)
                    self.assertTrue((fresh_state / "credentials.json").is_file())

            # P2-1 regression: First boot (no credentials.json), host env unset, and workbench.env contains
            # malformed VERA_DISABLE_FINISHED_MEMORY_ASK=true -> DesktopHost.runInitialization must read stderr
            # ValueError / exit 2, set backendFailureKind == 'ValueError', and report configuration error
            # (NOT directory permission error and NOT privateStateRejected)!
            wrapper = root / "zsjh-workbench-backend-stub.sh"
            wrapper.write_text(
                f"#!/bin/sh\ncd {str(ROOT)!r} && exec {str(sys.executable)!r} -m live.workbench_cli \"$@\"\n",
                encoding="utf-8",
            )
            wrapper.chmod(0o700)

            bad_init_state = root / "fresh-init-bad-envfile"
            bad_init_state.mkdir(mode=0o700)
            bad_init_env = bad_init_state / "workbench.env"
            bad_init_env.write_text(f"{FINISHED_MEMORY_ASK_DISABLE_ENV}=true\n", encoding="utf-8")
            bad_init_env.chmod(0o600)

            bad_init_probe = self._run_swift_probe(
                {
                    "VERA_WORKBENCH_STATE_DIR": str(bad_init_state),
                    "VERA_WORKBENCH_OUTPUT_ROOT": str(root / "fresh-out-bad-envfile"),
                    "W04_TEST_INIT_EXECUTABLE": str(wrapper),
                }
            )
            self.assertEqual(bad_init_probe.returncode, 3, bad_init_probe.stderr)
            bad_init_result = json.loads(bad_init_probe.stdout)
            self.assertFalse(bad_init_result["ok"])
            self.assertEqual(bad_init_result["failure_kind"], "ValueError")
            self.assertFalse(bad_init_result["private_state_rejected"])
            self.assertIn("VERA_DISABLE_FINISHED_MEMORY_ASK", bad_init_result["error"])
            self.assertNotIn("目录权限", bad_init_result["error"])
            self.assertFalse((bad_init_state / "credentials.json").exists())

            # Verify exit code 78 (symlink state dir) STILL routes to rejectPrivateState() and original message!
            real_target = root / "real-private-state"
            real_target.mkdir(mode=0o700)
            symlink_state = root / "symlink-private-state"
            symlink_state.symlink_to(real_target)
            priv_probe = self._run_swift_probe(
                {
                    "VERA_WORKBENCH_STATE_DIR": str(symlink_state),
                    "VERA_WORKBENCH_OUTPUT_ROOT": str(root / "fresh-out-symlink"),
                    "W04_TEST_INIT_EXECUTABLE": str(wrapper),
                }
            )
            self.assertEqual(priv_probe.returncode, 3, priv_probe.stderr)
            priv_result = json.loads(priv_probe.stdout)
            self.assertFalse(priv_result["ok"])
            self.assertTrue(priv_result["private_state_rejected"])
            self.assertIn("目录权限", priv_result["error"])

            # Invalid explicit values in CLI env, DesktopHost env, or isolated workbench.env must all log error & stop.
            with calls_lock:
                calls_before_invalid = len(receiver.calls)
            invalid_cases = [
                (idx, launcher, env_val, file_val)
                for idx, (launcher, env_val, file_val) in enumerate(
                    [
                        ("cli", "true", "1"),
                        ("cli", "2", "0"),
                        ("cli", "yes", None),
                        ("cli", " ", "1"),
                        ("cli", None, "true"),
                        ("cli", None, "2"),
                        ("desktop_host", "true", "1"),
                        ("desktop_host", "2", None),
                        ("desktop_host", " ", "0"),
                        ("desktop_host", None, "yes"),
                    ],
                    1,
                )
            ]

            def run_invalid_case(item):
                idx, launcher, env_val, file_val = item
                if launcher == "desktop_host" and env_val is not None:
                    probe = self._run_swift_probe({FINISHED_MEMORY_ASK_DISABLE_ENV: env_val})
                    return item, probe.returncode, probe.stderr

                inv_env_file = root / f"invalid-{idx}.env"
                if file_val is not None:
                    inv_env_file.write_text(
                        f"{FINISHED_MEMORY_ASK_DISABLE_ENV}={file_val}\n",
                        encoding="utf-8",
                    )
                    inv_env_file.chmod(0o600)

                child_env = {"HOME": str(root), "PATH": "/usr/bin:/bin", "TMPDIR": str(root)}
                if launcher == "desktop_host":
                    probe = self._run_swift_probe({})
                    if probe.returncode != 0:
                        raise AssertionError(f"swift probe failed: {probe.stderr}")
                    child_env = dict(json.loads(probe.stdout)["backend_env"])
                elif env_val is not None:
                    child_env[FINISHED_MEMORY_ASK_DISABLE_ENV] = env_val

                res = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "live.workbench_cli",
                        "serve",
                        "--state-dir",
                        str(template_state),
                        "--env-file",
                        str(inv_env_file),
                        "--output-root",
                        str(template_out),
                        "--port",
                        "0",
                        "--desktop",
                    ],
                    cwd=str(ROOT),
                    env=child_env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
                return item, res.returncode, res.stderr

            with ThreadPoolExecutor(max_workers=3) as pool:
                invalid_results = list(pool.map(run_invalid_case, invalid_cases))

            for item, rc, stderr in invalid_results:
                _, launcher, env_val, file_val = item
                with self.subTest(invalid_launcher=launcher, env_val=env_val, file_val=file_val):
                    self.assertEqual(rc, 2)
                    self.assertIn("VERA_DISABLE_FINISHED_MEMORY_ASK", stderr)
            with calls_lock:
                self.assertEqual(len(receiver.calls), calls_before_invalid)


if __name__ == "__main__":
    unittest.main()
