"""Darwin-only platform contract tests extracted from cross-platform suites.

Exercises macOS-only primitives (Accelerate vDSP, macOS Application Support path
derivation, APFS st_birthtime entity rebinding, and APFS case-insensitive vault
overlap checks) so the remaining cross-platform suites execute cleanly on Linux.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import ctypes as C
import errno
import gc
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from flask import Flask, g

from live.business_memory import _recent_pairs
from live.local_files import StateDirectoryError, require_private_state_directory
from live.minutes_pipeline import ScanPage, generate
from live.minutes_restore import default_authority_roots, install
from live.minutes_service import init
from live.model_transport import ModelSessions
from live.obsidian_api import register_obsidian
from live.store import LiveError, LiveStore
from live.workbench import Workbench
from live.workbench_audio_codec import _soft_limit_slice, _vdsp_api
from live.workbench_contracts import NewMeeting, Utterance
from live_api import create_app
from tests.workbench_search_fixture import create_app as create_search_app


def _sample_v2_model(quote_text: str):
    def model(system, data, contract, validate, **kw):
        src = {"span": 1, "quote": quote_text}
        if contract is ScanPage:
            claims = [
                {
                    "kind": "action",
                    "text": "下周交方案",
                    "state": "assigned",
                    "topic": "方案",
                    "refs": [src],
                    "fields": [
                        {"field": "deliverable", "value": "交方案", "refs": [src]},
                        {"field": "due", "value": "下周", "refs": [src]},
                    ],
                }
            ]
            return validate(contract.model_validate({"coverage": [1], "claims": claims}))
        verdicts = [
            {
                "candidate": 1,
                "disposition": "retain",
                "supported_text": "交方案",
                "supported_fields": ["deliverable", "due"],
                "verified_state": "assigned",
                "evidence": [src],
                "emphasis": True,
            }
        ]
        return validate(contract.model_validate({"verdicts": verdicts}))

    return model


@unittest.skipUnless(sys.platform == "darwin", "macOS-only platform contracts")
class DarwinPlatformContractTests(unittest.TestCase):
    def test_darwin_native_acl_enforces_real_chmod_rules_and_non_enoent_fail_closed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            state = root / "state"
            state.mkdir(mode=0o700)
            try:
                # Clean directory passes via native ctypes without spawning /bin/ls.
                with patch("live.local_files.subprocess.run", side_effect=AssertionError("unexpected /bin/ls spawn")):
                    require_private_state_directory(state)

                # Deny ACL + read-only allow ACL with inheritance flags pass.
                subprocess.run(["/bin/chmod", "+a", "everyone deny delete", str(root)], check=True, capture_output=True)
                subprocess.run(
                    [
                        "/bin/chmod",
                        "+a",
                        "everyone allow list,search,readattr,readextattr,readsecurity,file_inherit,directory_inherit",
                        str(root),
                    ],
                    check=True,
                    capture_output=True,
                )
                require_private_state_directory(state)

                # Any write-like allow grant fails closed.
                for grant in ("add_subdirectory", "add_file", "delete", "writeattr"):
                    with self.subTest(grant=grant):
                        subprocess.run(["/bin/chmod", "-N", str(root)], check=True, capture_output=True)
                        subprocess.run(
                            ["/bin/chmod", "+a", f"everyone allow {grant}", str(root)],
                            check=True,
                            capture_output=True,
                        )
                        with self.assertRaises(StateDirectoryError):
                            require_private_state_directory(state)

                subprocess.run(["/bin/chmod", "-N", str(root)], check=True, capture_output=True)

                # Execute-only (0100) ancestor directory still passes (matches /bin/ls -dleq).
                exec_parent = root / "exec_only"
                exec_parent.mkdir(mode=0o700)
                nested = exec_parent / "state"
                nested.mkdir(mode=0o700)
                exec_parent.chmod(0o100)
                try:
                    require_private_state_directory(nested)
                finally:
                    exec_parent.chmod(0o700)

                # Non-ENOENT errno from acl_get_file must fail closed.
                class _FakeACLAPI:
                    def acl_get_file(self, _path, _kind):
                        C.set_errno(errno.EACCES)
                        return None

                with patch("live.local_files._darwin_acl_api", return_value=_FakeACLAPI()):
                    with self.assertRaises(StateDirectoryError):
                        require_private_state_directory(state)
            finally:
                subprocess.run(["/bin/chmod", "-N", str(root)], check=False, capture_output=True)

    def _make_prod_like_app(self, state_dir: Path, *, minutes_v2=True, extra=None):
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        out_dir = state_dir.parent / "outputs"
        out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        cfg = {
            "TESTING": False,
            "WORKBENCH_ROOT": out_dir,
            "WORKBENCH_CAPABILITIES": {
                "model_enabled": True,
                "search_enabled": False,
                "minutes_v2": minutes_v2,
            },
            "WORKBENCH_SPEECH_TOKEN": "synthetic-native-token",
        }
        if extra:
            cfg.update(extra)
        app = create_app(state_dir / "workbench.sqlite3", cfg)
        wb = app.extensions["workbench"]
        return app, wb

    def test_d01_macos_production_path_derivation_and_symlink_fail_closed(self):
        import pwd

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        fake_home = Path(tmp.name).resolve() / "home"
        app_support = fake_home / "Library/Application Support"
        prod_state = app_support / "ZSJH/Workbench"
        prod_state.mkdir(parents=True, mode=0o700)
        db = prod_state / "workbench.sqlite3"
        fake_pw = type("PW", (), {"pw_dir": str(fake_home)})()
        with patch.object(pwd, "getpwuid", return_value=fake_pw):
            auth, backup = default_authority_roots(db)
            self.assertEqual(app_support / "ZSJH-Minutes-Authority", auth)
            self.assertEqual(app_support / "ZSJH", backup)

        # If pwd lookup fails on a production-shaped path, must fail closed (None, None), NOT fall inside ZSJH/
        with patch.object(pwd, "getpwuid", side_effect=KeyError("missing")):
            self.assertEqual((None, None), default_authority_roots(db))

        # Symlink in VERA_MINUTES_AUTHORITY_ROOT must be rejected (never resolved away!)
        real_auth = Path(tmp.name).resolve() / "real-auth"
        real_auth.mkdir(mode=0o700)
        link_auth = Path(tmp.name).resolve() / "link-auth"
        link_auth.symlink_to(real_auth)
        with patch.dict(os.environ, {"VERA_MINUTES_AUTHORITY_ROOT": str(link_auth)}):
            _app_sym, wb_sym = self._make_prod_like_app(Path(tmp.name).resolve() / "st-sym", minutes_v2=True)
            self.addCleanup(wb_sym.store.close)
            self.assertTrue(wb_sym.store._minutes_restore_fence.bootstrap_error)

    def test_model_sessions_pool_vdsp_limiter_and_recent_pairs(self):
        sessions = ModelSessions()
        for _ in range(8):
            with ThreadPoolExecutor(max_workers=3) as pool:
                list(
                    pool.map(
                        lambda _: (lambda ctx: (ctx.__enter__(), ctx.__exit__(None, None, None)))(sessions.acquire()),
                        range(3),
                    )
                )
        gc.collect()
        self.assertLessEqual(len(sessions.sessions), 3)
        sessions.close()
        self.assertEqual(len(sessions.sessions), 0)

        samples = [-2.2, -1.1, -0.85, -0.4, 0.0, 0.4, 0.85, 0.95, 1.8]
        arr = (C.c_float * len(samples))(*samples)
        peak = C.c_float()
        _soft_limit_slice(_vdsp_api(), arr, 0, len(samples), peak)
        for orig, got in zip(samples, arr):
            expected = (
                orig
                if abs(orig) <= 0.85
                else math.copysign(0.85 + 0.14 * math.tanh((abs(orig) - 0.85) / 0.14), orig)
            )
            self.assertAlmostEqual(got, expected, places=5)

        long_text = "".join(f"a{i:03d}" for i in range(400)) + "星桥网关鸿蒙验收"
        recent = _recent_pairs(long_text, limit=800)
        for bigram in ("星桥", "网关", "鸿蒙", "验收"):
            self.assertIn(bigram, recent)

    def test_moved_entity_is_not_guessed_reuse_requires_per_meeting_selection(self):
        tmp = tempfile.TemporaryDirectory(prefix="vera-cross-meeting-", dir="/tmp")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        store = LiveStore(root / "state" / "test.sqlite")
        self.addCleanup(store.close)
        store.seed(fixture=True)
        owner = store.authenticate("fixture-owner-0")
        wb = Workbench(store, root / "outputs")
        docs = {}
        app = Flask(__name__)
        app.config.update(TESTING=True, WORKBENCH_SPEECH_TOKEN="synthetic-bridge")

        @app.before_request
        def auth():
            g.member = owner

        @app.errorhandler(LiveError)
        def err(x):
            return {"error": str(x)}, x.status

        install(app, wb, init)
        svc = register_obsidian(app, wb, lambda _actor, mid: deepcopy(docs[mid]))
        self.addCleanup(svc.close)
        client = app.test_client()
        vroot = root / "合成库"
        vroot.mkdir()
        (vroot / ".obsidian").mkdir()
        for folder in ("人物", "归档", "会务", "权限外"):
            (vroot / folder).mkdir()
        vid = svc.select(owner, str(vroot))["id"]

        def epoch():
            return svc.list(owner)["vaults"][0]["epoch"]

        svc.configure(
            owner,
            vid,
            {
                "enabled": True,
                "outputs": ["minutes", "knowledge"],
                "folder": "会务",
                "match_folders": ["人物", "归档", "会务"],
                "ack_local_visibility": True,
                "expected_epoch": epoch(),
            },
        )
        for mid in ("a", "b"):
            with store.transaction() as db:
                store._put(
                    db,
                    "wb_meeting",
                    mid,
                    {
                        "id": mid,
                        "project_id": owner["project_id"],
                        "title": "试点 " + mid,
                        "state": "ended",
                        "created_at": 123.0,
                    },
                )
                store._put(
                    db,
                    "wb_segment",
                    mid + ":seg-" + mid,
                    {"id": "seg-" + mid, "meeting_id": mid, "revision": 1},
                )
            docs[mid] = {
                "title": "试点 " + mid,
                "complete": True,
                "revision": 1,
                "sections": {},
            }

        def base(mid):
            return "/live/v2/meetings/" + mid + "/vaults/" + vid

        def candidate(key):
            out = client.post("/live/v2/vaults/" + vid + "/entities", json={"query": key})
            self.assertEqual(out.status_code, 200, out.json)
            return out.json

        f = vroot / "人物" / "赵.md"
        f.write_text('---\naliases: ["负责人赵"]\n---\n手写。')
        orig = f.read_bytes()
        routes = base("a") + "/bindings"
        hit = candidate("负责人赵")["candidates"][0]
        bound = client.post(
            routes,
            json={
                "query": "负责人赵",
                "candidate": hit["candidate"],
                "scope": "reusable",
                "expected_epoch": epoch(),
            },
        )
        self.assertEqual(bound.status_code, 200, bound.json)
        rid = bound.json["id"]
        scope = client.get(base("b") + "/bindings").json
        self.assertFalse(scope["items"])
        self.assertEqual(scope["reusable"][0]["id"], rid)
        active = client.post(
            base("b") + "/bindings/" + rid + "/apply",
            json={"expected_epoch": epoch()},
        )
        self.assertTrue(active.json["active"], active.json)
        moved = vroot / "归档" / "赵.md"
        f.rename(moved)
        f.write_text('---\naliases: ["负责人赵"]\n---\n同名人。')
        self.assertFalse(client.get(routes).json["items"][0]["active"])
        cs = candidate("负责人赵")["candidates"]
        self.assertEqual(len(cs), 2)

        def rebind(path):
            return client.post(
                routes + "/" + rid + "/rebind",
                json={
                    "query": "负责人赵",
                    "candidate": next(x for x in cs if x["path"] == path)["candidate"],
                    "confirmed": True,
                    "expected_epoch": epoch(),
                },
            )

        self.assertEqual(rebind("人物/赵.md").status_code, 409)
        self.assertEqual(rebind("归档/赵.md").status_code, 200)
        self.assertEqual(moved.read_bytes(), orig)
        self.assertFalse(client.get(base("b") + "/bindings").json["items"][0]["active"])
        moved.rename(vroot / "权限外" / "赵.md")
        self.assertFalse(client.get(routes).json["items"][0]["active"])

    def test_p2_17_darwin_case_variant_storage_and_vault_overlap(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        app = create_search_app(
            root / "state" / "workbench.sqlite3",
            {
                "TESTING": True,
                "WORKBENCH_ROOT": root / "archives" / "meetings",
                "WORKBENCH_SPEECH_TOKEN": "synthetic-native-token",
                "WORKBENCH_CAPABILITIES": {
                    "model_enabled": True,
                    "search_enabled": False,
                    "minutes_v2": True,
                },
            },
        )
        wb = app.extensions["workbench"]
        self.addCleanup(wb.store.close)
        seed = wb.store.seed(fixture=True)
        owner, _, _, agent = [wb.store.authenticate(m["token"]) for m in seed["members"]]
        service = wb.obsidian
        client = app.test_client()
        h = {"Authorization": "Bearer fixture-owner-0"}
        native_h = {**h, "X-ZSJH-Speech-Token": "synthetic-native-token"}
        vault = root / "workspaces" / "TeamVault"
        vault.mkdir(parents=True)
        (vault / ".obsidian").mkdir()
        mid = wb.create(owner, NewMeeting(title="合成库大小写审计", data_scope="synthetic"))["id"]
        wb.utterance(
            owner,
            mid,
            Utterance(text="你牵头，下周交方案，统一采用双人复核机制。", segment_id="s1"),
        )
        wb.control(owner, mid, "end")
        work = wb.summary_work(agent)
        wb.finish_summary(
            agent,
            work,
            generate(_sample_v2_model("你牵头，下周交方案，统一采用双人复核机制。"), work),
        )

        sel = client.post("/live/v2/vaults/native-select", headers=native_h, json={"path": str(vault)})
        self.assertEqual(200, sel.status_code, sel.json)
        vid = sel.json["vault"]["id"]

        upper_vault = vault.parent / "TEAMVAULT"
        if not upper_vault.exists():
            self.skipTest("Volume is case-sensitive")

        # Case-variant storage inside vault is blocked.
        resp = client.put(
            "/live/v2/storage",
            headers=h,
            json={"output_root": str(upper_vault / "SubDir")},
        )
        self.assertEqual(409, resp.status_code, resp.json)

        # Case-variant native-select returns the existing vault instead of a duplicate grant.
        again = client.post(
            "/live/v2/vaults/native-select", headers=native_h, json={"path": str(upper_vault)}
        )
        self.assertEqual(200, again.status_code, again.json)
        self.assertEqual(vid, again.json["vault"]["id"])
        self.assertEqual(1, len(service.list(owner)["vaults"]))

        # Case-variant match_folders ("vera") vs export folder ("Vera") after atomic save must not self-conflict.
        (vault / "Vera").mkdir(exist_ok=True)
        v_info = service.list(owner)["vaults"][0]
        service.configure(
            owner,
            vid,
            {
                "expected_epoch": v_info["epoch"],
                "enabled": True,
                "outputs": ["minutes"],
                "folder": "Vera",
                "match_folders": ["vera"],
                "purposes": ["organize"],
                "ack_local_visibility": True,
            },
        )
        pub = service.export(
            owner,
            mid,
            {"vault_id": vid, "mode": "publish", "kinds": ["minutes"]},
        )
        note_path = vault / pub["items"][0]["path"]
        edited_bytes = note_path.read_bytes() + "\n用户原子保存补充备注\n".encode()
        tmp_note = note_path.with_name(".atomic-save.md")
        tmp_note.write_bytes(edited_bytes)
        os.replace(tmp_note, note_path)
        prev_after = service.export(
            owner,
            mid,
            {"vault_id": vid, "mode": "preview", "kinds": ["minutes"]},
        )
        self.assertTrue(prev_after["items"][0]["edited"])


if __name__ == "__main__":
    unittest.main()
