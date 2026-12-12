"""Keep React + Liquid Glass workbench build, API endpoints, and DesktopHost native bridge in sync."""

from html.parser import HTMLParser
from pathlib import Path
import re
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]


class Document(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.nodes = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.nodes.append((tag, dict(attrs)))


class WorkbenchFrontendContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = (ROOT / "templates/workbench.html").read_text()
        cls.doc = Document(cls.html)
        cls.frontend_src = "\n".join(
            p.read_text()
            for p in sorted((ROOT / "frontend/src").rglob("*.ts*"))
            if "components/liquid-glass" not in str(p) and "__tests__" not in str(p)
        )
        cls.native_swift = (ROOT / "native/Sources/DesktopHost/DesktopHost.swift").read_text()

    def test_workbench_template_mounts_built_assets_without_inline_scripts(self):
        scripts = [attrs for tag, attrs in self.doc.nodes if tag == "script"]
        links = [attrs for tag, attrs in self.doc.nodes if tag == "link" and attrs.get("rel") == "stylesheet"]
        self.assertTrue(any(a.get("src") == "/static/app/workbench.js" for a in scripts))
        self.assertTrue(any(a.get("href") == "/static/app/workbench.css" for a in links))
        self.assertTrue(all("src" in a for a in scripts), "Inline <script> violates strict script-src 'self'")
        self.assertTrue((ROOT / "static/app/workbench.js").is_file())
        self.assertTrue((ROOT / "static/app/workbench.css").is_file())
        self.assertGreater((ROOT / "static/app/workbench.js").stat().st_size, 50_000)

    def test_desktop_host_native_bridge_and_dom_contract_stay_in_sync(self):
        # Mandatory hidden #meeting-select read by DesktopHost.swift:1483
        self.assertIn('id="meeting-select"', self.frontend_src)
        for token in (
            "__ZSJH_WORKBENCH_ACCESS__",
            "__ZSJH_THEME_PREFERENCE__",
            "__ZSJH_LAYOUT_PREFERENCE__",
            "__ZSJH_DENSITY_PREFERENCE__",
            "zsjh-native-state",
            "zsjh-show-recording",
            "zsjh-storage-changed",
            "zsjh-meeting-dirty",
            "zsjh-speech-settings-changed",
        ):
            self.assertIn(token, self.frontend_src, f"Missing native bridge symbol {token}")
            self.assertIn(token, self.native_swift, f"DesktopHost missing symbol {token}")

        # Qwen3-ASR must be named cleanly without hype suffix
        self.assertIn("Qwen3-ASR", self.frontend_src)
        self.assertNotIn("本机高精度", self.frontend_src)

        # Every action declared in NativeAction must exist in DesktopHost.swift
        bridge_src = (ROOT / "frontend/src/lib/nativeBridge.ts").read_text()
        block = bridge_src.split("export type NativeAction =", 1)[1].split("export interface", 1)[0]
        actions = re.findall(r"'([A-Za-z]+)'", block)
        self.assertGreaterEqual(len(actions), 34)
        for action in actions:
            self.assertIn(f'"{action}"', self.native_swift, f"DesktopHost missing action {action}")

    def test_browser_retains_server_backed_operations(self):
        required_routes = [
            "/live/v2/home",
            "/live/v2/meetings",
            "/live/v2/settings",
            "/live/v2/settings/speech",
            "/live/v2/settings/archive",
            "/live/v2/settings/memory",
            "/live/v2/settings/business-memory",
            "/live/v2/storage",
            "/live/v2/feishu/settings",
            "/live/v2/feishu/status",
            "/live/v2/ask/sessions",
            "/live/v2/ask/models",
            "/live/v2/ask",
            "/live/v2/artifacts/",
            "/summary-revisions",
            "/files/merge-audio",
            "/speech-authorization",
            "/detection-tasks/",
        ]
        for route in required_routes:
            self.assertIn(route, self.frontend_src, f"Missing backend route {route}")

    def test_vitest_frontend_regression_suite_passes(self):
        import os

        if os.environ.get("VERA_SKIP_VITEST_SUBPROCESS") == "1":
            return
        in_ci = os.environ.get("CI", "").strip().lower() in {"1", "true", "yes"}
        pnpm = shutil.which("pnpm")
        if not pnpm:
            for candidate in (Path.home() / ".local/bin/pnpm", Path("/opt/homebrew/bin/pnpm")):
                if candidate.is_file():
                    pnpm = str(candidate)
                    break
        node_modules_ready = (ROOT / "frontend/node_modules").is_dir()
        if not pnpm or not node_modules_ready:
            if in_ci:
                self.fail("pnpm and frontend/node_modules are mandatory in CI")
            self.skipTest("pnpm or frontend/node_modules not installed in local environment")
        env = dict(os.environ)
        pnpm_dir = str(Path(pnpm).parent)
        if pnpm_dir not in env.get("PATH", "").split(os.pathsep):
            env["PATH"] = pnpm_dir + os.pathsep + env.get("PATH", "")
        proc = subprocess.run(
            [pnpm, "--dir", str(ROOT / "frontend"), "test"],
            capture_output=True,
            text=True,
            env=env,
            timeout=90,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
