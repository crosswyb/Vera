"""Targeted synthetic regression tests for Round 3 remediation (D-01 through D-10).

All fixtures are strictly synthetic and isolated inside temporary directories.
"""

from __future__ import annotations

from copy import deepcopy
import errno
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from live.minutes_pipeline import (
    Claim,
    Quote,
    ScanPage,
    Verdict,
    bind,
    catalog,
    connect_actions,
    generate,
    make_facts,
    permitted_role,
)
from live.minutes_restore import default_authority_roots, default_backup_root
from live.minutes_service import apply_events, init, make_projection, render
from live.obsidian_files import (
    VaultFS,
    frontmatter_all_vera_ids,
    frontmatter_scalar,
    frontmatter_vera_id,
    is_vera_generated_header,
)
from live.obsidian_query import markdown_metadata
from live.obsidian_suppression import Denials
from live.store import LiveError, encode
from live.workbench_cli import _minutes_authority_config, _raise_nofile_limit
from live.workbench_contracts import NewMeeting, Utterance
from live_api import create_app


class MinutesRestoreRemediationTests(unittest.TestCase):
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

    def _seed_meeting(self, wb, *, text="下午乙组会我来约。"):
        seed = wb.store.seed(fixture=True)
        owner = wb.store.authenticate("fixture-owner-0")
        agent = wb.store.authenticate("fixture-agent-3")
        mid = wb.create(owner, NewMeeting(title="合成验证会", data_scope="synthetic"))["id"]
        wb.utterance(owner, mid, Utterance(text=text, segment_id="s1"))
        wb.control(owner, mid, "end")
        return seed, owner, agent, mid

    def test_d01_production_non_tmp_style_path_provisions_upgrades_and_rejects_missing_witness(self):
        # Simulate a non-/tmp production-style path without VERA_WORKBENCH_* env vars.
        base = Path(tempfile.mkdtemp(prefix="vera-d01-", dir=str(Path.home() / ".cache" if (Path.home() / ".cache").exists() else tempfile.gettempdir()))).resolve()
        self.addCleanup(lambda: shutil.rmtree(base, ignore_errors=True))
        state_dir = base / "Workbench"
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("VERA_WORKBENCH_STATE_DIR", None)
            os.environ.pop("VERA_WORKBENCH_OUTPUT_ROOT", None)
            os.environ.pop("VERA_MINUTES_AUTHORITY_ROOT", None)
            # Verify CLI authority derivation works cleanly for any state_dir
            cli_cfg = _minutes_authority_config(state_dir / "workbench.sqlite3")
            self.assertIsNotNone(cli_cfg["WORKBENCH_MINUTES_AUTHORITY_ROOT"])
            self.assertIsNotNone(cli_cfg["WORKBENCH_MINUTES_BACKUP_ROOT"])

            app, wb = self._make_prod_like_app(state_dir, minutes_v2=True)
            self.addCleanup(wb.store.close)
            fence = wb.store._minutes_restore_fence
            self.assertFalse(fence.bootstrap_error)
            self.assertIsNotNone(fence.authority)
            _, _, _, mid = self._seed_meeting(wb)
            h = {"Authorization": "Bearer fixture-owner-0"}
            c = app.test_client()
            r = c.put(f"/live/v2/meetings/{mid}/personal-notes/n1", headers=h, json={"text": "正式路径手记", "expected_revision": 0})
            self.assertEqual(200, r.status_code, r.data)
            r2 = c.get(f"/live/v2/meetings/{mid}/minutes?section=focus", headers=h)
            self.assertEqual(200, r2.status_code, r2.data)
            wb.store.close()

            # Restart against same directory: reads and writes continue working
            app2, wb2 = self._make_prod_like_app(state_dir, minutes_v2=True)
            self.addCleanup(wb2.store.close)
            self.assertFalse(wb2.store._minutes_restore_fence.bootstrap_error)
            c2 = app2.test_client()
            self.assertEqual(200, c2.get(f"/live/v2/meetings/{mid}/personal-notes", headers=h).status_code)
            witness_file = wb2.store._minutes_restore_fence.authority / wb2.store._minutes_restore_fence.file_name
            self.assertTrue(witness_file.is_file())
            wb2.store.close()

            # Removing the real witness file must still fail closed with 409!
            witness_file.unlink()
            app3, wb3 = self._make_prod_like_app(state_dir, minutes_v2=True)
            self.addCleanup(wb3.store.close)
            self.assertTrue(wb3.store._minutes_restore_fence.bootstrap_error)
            r_denied = app3.test_client().get(f"/live/v2/meetings/{mid}/personal-notes", headers=h)
            self.assertEqual(409, r_denied.status_code)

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
            app_sym, wb_sym = self._make_prod_like_app(Path(tmp.name).resolve() / "st-sym", minutes_v2=True)
            self.addCleanup(wb_sym.store.close)
            self.assertTrue(wb_sym.store._minutes_restore_fence.bootstrap_error)

    def test_d02_phase2_transient_failure_bumps_write_version_rejects_rollback_and_settles(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state_dir = Path(tmp.name).resolve() / "state"
        app, wb = self._make_prod_like_app(state_dir, minutes_v2=True)
        self.addCleanup(wb.store.close)
        _, _, _, mid = self._seed_meeting(wb)
        h = {"Authorization": "Bearer fixture-owner-0"}
        c = app.test_client()
        fence = wb.store._minutes_restore_fence
        self.assertEqual(200, c.put(f"/live/v2/meetings/{mid}/personal-notes/n1", headers=h, json={"text": "v1", "expected_revision": 0}).status_code)

        # Save snapshot BEFORE failing Phase 2
        chk = sqlite3.connect(state_dir / "workbench.sqlite3")
        chk.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        chk.close()
        before_snap = Path(tmp.name).resolve() / "before-p2.sqlite3"
        shutil.copy2(state_dir / "workbench.sqlite3", before_snap)

        # Fail ONLY the 2nd _write_state call (Phase 2 settle) with ENOSPC
        real_write_state = fence._write_state
        calls = {"n": 0}

        def fail_phase2(folder, committed, pending=None):
            calls["n"] += 1
            if pending is None and calls["n"] >= 2:
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_write_state(folder, committed, pending)

        ver_before = wb.store.write_version
        with patch.object(fence, "_write_state", side_effect=fail_phase2):
            r = c.put(f"/live/v2/meetings/{mid}/personal-notes/n1", headers=h, json={"text": "v2", "expected_revision": 1})
            # Phase 2 failure MUST return 503 (never silent 200!) and STILL bump write_version!
            self.assertEqual(503, r.status_code, r.data)
        self.assertGreater(wb.store.write_version, ver_before)
        self.assertIsNotNone(fence._unsettled_after)

        # Once disk space returns, next read settles witness to single `after` and succeeds
        r_ok = c.get(f"/live/v2/meetings/{mid}/personal-notes", headers=h)
        self.assertEqual(200, r_ok.status_code, r_ok.data)
        self.assertIsNone(fence._unsettled_after)
        self.assertEqual("v2", r_ok.json["notes"][0]["text"])
        wb.store.close()

        # Restoring pre-commit snapshot `before` MUST now be rejected with 409 (no laundering!)
        for suf in ("-wal", "-shm"):
            p = Path(str(state_dir / "workbench.sqlite3") + suf)
            if p.exists():
                p.unlink()
        shutil.copy2(before_snap, state_dir / "workbench.sqlite3")
        app2, wb2 = self._make_prod_like_app(state_dir, minutes_v2=True)
        self.addCleanup(wb2.store.close)
        self.assertEqual(409, app2.test_client().get(f"/live/v2/meetings/{mid}/personal-notes", headers=h).status_code)

    def test_d03_index_monitor_preserves_jobs_on_transient_503(self):
        from live.obsidian_monitor import IndexMonitor

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state_dir = Path(tmp.name).resolve() / "state"
        app, wb = self._make_prod_like_app(state_dir, minutes_v2=True)
        self.addCleanup(wb.store.close)
        self._seed_meeting(wb)
        svc = wb.obsidian
        vault = Path(tmp.name).resolve() / "mon-vault"
        vault.mkdir()
        (vault / ".obsidian").mkdir()
        (vault / "Notes").mkdir()
        h = {"Authorization": "Bearer fixture-owner-0"}
        nh = {**h, "X-ZSJH-Speech-Token": "synthetic-native-token"}
        c = app.test_client()
        v = c.post("/live/v2/vaults/native-select", headers=nh, json={"path": str(vault)}).json["vault"]
        c.put(f"/live/v2/vaults/{v['id']}", headers=h, json={"expected_epoch": v["epoch"], "read_folders": ["Notes"], "purposes": ["ask"], "ack_local_visibility": True})
        svc.index_monitor.refresh_registrations()
        self.assertIn(v["id"], svc.index_monitor.jobs)
        prior_jobs = dict(svc.index_monitor.jobs)
        with patch.object(svc, "grant", side_effect=LiveError("繁忙", 503)):
            svc.index_monitor.refresh_registrations()
        self.assertEqual(prior_jobs, svc.index_monitor.jobs)

    def test_d04_real_transcript_retracted_and_quarantined_v1_writes_still_work(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state_dir = Path(tmp.name).resolve() / "state"
        app, wb = self._make_prod_like_app(state_dir, minutes_v2=True)
        self.addCleanup(wb.store.close)
        _, owner, _, mid = self._seed_meeting(wb)
        h = {"Authorization": "Bearer fixture-owner-0"}
        c = app.test_client()
        self.assertEqual(200, c.put(f"/live/v2/meetings/{mid}/personal-notes/n1", headers=h, json={"text": "v1", "expected_revision": 0}).status_code)

        chk = sqlite3.connect(state_dir / "workbench.sqlite3")
        chk.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        chk.close()
        snap = Path(tmp.name).resolve() / "snap-retract.sqlite3"
        shutil.copy2(state_dir / "workbench.sqlite3", snap)

        # Insert real Vera retraction shape: type='transcript.retracted' (no boolean `retracted` key)
        with wb.store.transaction() as db:
            wb.store._put(
                db,
                "wb_segment",
                f"{mid}:s-ret",
                {
                    "id": "s-ret",
                    "segment_id": "s-ret",
                    "meeting_id": mid,
                    "project_id": owner["project_id"],
                    "revision": 2,
                    "text": "",
                    "type": "transcript.retracted",
                },
            )
        wb.store.close()
        for suf in ("-wal", "-shm"):
            p = Path(str(state_dir / "workbench.sqlite3") + suf)
            if p.exists():
                p.unlink()
        shutil.copy2(snap, state_dir / "workbench.sqlite3")
        app2, wb2 = self._make_prod_like_app(state_dir, minutes_v2=True)
        self.addCleanup(wb2.store.close)
        self.assertEqual(409, app2.test_client().get(f"/live/v2/meetings/{mid}/personal-notes", headers=h).status_code)

        # Even if the authority directory is removed at runtime (quarantine), unrelated V1 meeting updates must still succeed while V2 writes remain blocked (409)!
        shutil.rmtree(wb2.store._minutes_restore_fence.authority)
        with wb2.store.transaction() as db:
            m = wb2.store._get(db, "wb_meeting", mid)
            m["permissions"] = {"allow_model": False}
            wb2.store._put(db, "wb_meeting", mid, m)
        self.assertEqual(
            409,
            app2.test_client().put(f"/live/v2/meetings/{mid}/personal-notes/n1", headers=h, json={"text": "blocked", "expected_revision": 1}).status_code,
        )

    def test_d02_commit_failure_does_not_brick_db_and_crash_recovery_rejects_old_snapshot(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state_dir = Path(tmp.name).resolve() / "state"
        app, wb = self._make_prod_like_app(state_dir, minutes_v2=True)
        self.addCleanup(wb.store.close)
        _, _, _, mid = self._seed_meeting(wb)
        h = {"Authorization": "Bearer fixture-owner-0"}
        client = app.test_client()
        fence = wb.store._minutes_restore_fence

        # Initial write succeeds
        r0 = client.put(f"/live/v2/meetings/{mid}/personal-notes/n1", headers=h, json={"text": "初始手记", "expected_revision": 0})
        self.assertEqual(200, r0.status_code)

        # Save an older SQLite snapshot BEFORE next write
        old_db_backup = Path(tmp.name).resolve() / "old-snapshot.sqlite3"
        chk = sqlite3.connect(state_dir / "workbench.sqlite3")
        chk.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        chk.close()
        shutil.copy2(state_dir / "workbench.sqlite3", old_db_backup)

        # Inject SQLITE_FULL right at COMMIT time inside committing() (before COMMIT executes)
        conn = sqlite3.connect(state_dir / "workbench.sqlite3", isolation_level=None)
        self.addCleanup(conn.close)
        conn.execute("BEGIN IMMEDIATE")
        fence.begin(conn)
        conn.execute(
            "UPDATE wb_minutes_note SET rev=2, data=? WHERE id='n1'",
            (encode({"text": "满盘写入", "offset_ms": None}),),
        )
        with self.assertRaises(sqlite3.OperationalError):
            with fence.committing(conn):
                raise sqlite3.OperationalError("database or disk is full")
        fence.end(conn)
        self.assertFalse(conn.in_transaction)

        # DB must NOT be bricked: reads and subsequent writes succeed cleanly!
        r_after = client.get(f"/live/v2/meetings/{mid}/personal-notes", headers=h)
        self.assertEqual(200, r_after.status_code, r_after.data)
        self.assertEqual("初始手记", r_after.json["notes"][0]["text"])
        r_next = client.put(f"/live/v2/meetings/{mid}/personal-notes/n1", headers=h, json={"text": "恢复后写入", "expected_revision": 1})
        self.assertEqual(200, r_next.status_code, r_next.data)

        # Simulate a hard crash leaving a valid two-slot witness file (before, current)
        with wb.store.read_transaction() as db:
            cur_tok = fence.token(db)
        with fence._directory(lock=True) as folder:
            fence._write_state(folder, "a" * 64, cur_tok)
        wb.store.close()

        # Restart settles valid two-slot witness cleanly
        app2, wb2 = self._make_prod_like_app(state_dir, minutes_v2=True)
        self.addCleanup(wb2.store.close)
        self.assertEqual(200, app2.test_client().get(f"/live/v2/meetings/{mid}/personal-notes", headers=h).status_code)
        wb2.store.close()

        # Real rollback to an older SQLite snapshot MUST still be rejected with 409!
        for suf in ("-wal", "-shm"):
            p = Path(str(state_dir / "workbench.sqlite3") + suf)
            if p.exists():
                p.unlink()
        shutil.copy2(old_db_backup, state_dir / "workbench.sqlite3")
        app3, wb3 = self._make_prod_like_app(state_dir, minutes_v2=True)
        self.addCleanup(wb3.store.close)
        r_old = app3.test_client().get(f"/live/v2/meetings/{mid}/personal-notes", headers=h)
        self.assertEqual(409, r_old.status_code)

    def test_d03_transient_emfile_returns_503_and_recovers_without_false_tamper(self):
        self.assertIsNotNone(_raise_nofile_limit(4096))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state_dir = Path(tmp.name).resolve() / "state"
        app, wb = self._make_prod_like_app(state_dir, minutes_v2=True)
        self.addCleanup(wb.store.close)
        _, _, _, mid = self._seed_meeting(wb)
        h = {"Authorization": "Bearer fixture-owner-0"}
        client = app.test_client()
        fence = wb.store._minutes_restore_fence

        def boom(*_args, **_kwargs):
            raise OSError(errno.EMFILE, "Too many open files")

        with patch.object(fence, "_directory", side_effect=boom):
            r = client.get(f"/live/v2/meetings/{mid}/minutes?section=focus", headers=h)
            self.assertEqual(503, r.status_code, r.data)
            self.assertIn("繁忙", r.json["error"])
            self.assertNotIn("不一致", r.json["error"])

        # Immediately recovers once transient OS pressure ends
        r_ok = client.get(f"/live/v2/meetings/{mid}/minutes?section=focus", headers=h)
        self.assertEqual(200, r_ok.status_code, r_ok.data)

    def test_d04_single_sqlite_rollback_after_permission_segment_member_or_material_revocation_blocked(self):
        for case in ("meeting_permission", "segment_retract", "member_disable", "local_material_delete"):
            with self.subTest(case=case):
                tmp = tempfile.TemporaryDirectory()
                self.addCleanup(tmp.cleanup)
                state_dir = Path(tmp.name).resolve() / "state"
                app, wb = self._make_prod_like_app(state_dir, minutes_v2=True)
                self.addCleanup(wb.store.close)
                _, owner, _, mid = self._seed_meeting(wb)
                h = {"Authorization": "Bearer fixture-owner-0"}
                client = app.test_client()
                self.assertEqual(
                    200,
                    client.put(f"/live/v2/meetings/{mid}/personal-notes/n1", headers=h, json={"text": "有效", "expected_revision": 0}).status_code,
                )
                if case == "local_material_delete":
                    with wb.store.transaction() as db:
                        db.execute(
                            "INSERT INTO wb_local_material VALUES(?,?,?,?,?,?)",
                            ("doc1", mid, "方案.pdf", 1, 1000.0, ""),
                        )
                chk = sqlite3.connect(state_dir / "workbench.sqlite3")
                chk.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                chk.close()
                snap = Path(tmp.name).resolve() / f"snap-{case}.sqlite3"
                shutil.copy2(state_dir / "workbench.sqlite3", snap)

                # Apply security-relevant revocation WITHOUT touching wb_minutes_* tables
                with wb.store.transaction() as db:
                    if case == "meeting_permission":
                        m = wb.store._get(db, "wb_meeting", mid)
                        m["permissions"] = {"allow_model": False}
                        wb.store._put(db, "wb_meeting", mid, m)
                    elif case == "segment_retract":
                        wb.store._put(
                            db,
                            "wb_segment",
                            f"{mid}:s2",
                            {
                                "id": "s2",
                                "segment_id": "s2",
                                "meeting_id": mid,
                                "project_id": owner["project_id"],
                                "revision": 1,
                                "text": "已撤回句段",
                                "type": "transcript.final",
                                "retracted": True,
                            },
                        )
                    elif case == "member_disable":
                        mem = wb.store._get(db, "member", "member-1") if db.execute("SELECT 1 FROM records WHERE kind='member' AND id='member-1'").fetchone() else None
                        if mem is None:
                            row = db.execute("SELECT id, data FROM records WHERE kind='member' AND json_extract(data,'$.role')!='owner' LIMIT 1").fetchone()
                            mid_mem, mem = row[0], json.loads(row[1])
                        else:
                            mid_mem = "member-1"
                        mem["enabled"] = False
                        wb.store._put(db, "member", mid_mem, mem)
                    elif case == "local_material_delete":
                        db.execute("DELETE FROM wb_local_material WHERE doc_id='doc1'")

                wb.store.close()
                for suf in ("-wal", "-shm"):
                    p = Path(str(state_dir / "workbench.sqlite3") + suf)
                    if p.exists():
                        p.unlink()
                shutil.copy2(snap, state_dir / "workbench.sqlite3")

                app2, wb2 = self._make_prod_like_app(state_dir, minutes_v2=True)
                self.addCleanup(wb2.store.close)
                r = app2.test_client().get(f"/live/v2/meetings/{mid}/personal-notes", headers=h)
                self.assertEqual(409, r.status_code, f"rollback not blocked for {case}")


class ObsidianRemediationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.app = create_app(
            self.root / "state" / "workbench.sqlite3",
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_SPEECH_TOKEN": "native-secret",
                "WORKBENCH_CAPABILITIES": {
                    "model_enabled": True,
                    "search_enabled": False,
                    "minutes_v2": True,
                },
            },
        )
        self.wb = self.app.extensions["workbench"]
        self.addCleanup(self.wb.store.close)
        self.wb.store.seed(fixture=True)
        self.owner = self.wb.store.authenticate("fixture-owner-0")
        self.agent = self.wb.store.authenticate("fixture-agent-3")
        self.h = {"Authorization": "Bearer fixture-owner-0"}
        self.nh = {**self.h, "X-ZSJH-Speech-Token": "native-secret"}
        self.client = self.app.test_client()
        self.vault = self.root / "合成笔记库"
        self.vault.mkdir()
        (self.vault / ".obsidian").mkdir()
        (self.vault / "会议").mkdir()
        (self.vault / "人物").mkdir()

    def _create_ended_meeting_with_v2(self, text="验收范围限甲区，由王甲负责提交方案。"):
        mid = self.wb.create(self.owner, NewMeeting(title="合成验证", data_scope="synthetic"))["id"]
        self.wb.utterance(self.owner, mid, Utterance(text=text, segment_id="s1"))
        self.wb.control(self.owner, mid, "end")
        work = self.wb.summary_work(self.agent)

        def model(system, data, contract, validate, **kw):
            src = {"span": 1, "quote": text}
            if contract is ScanPage:
                return validate(
                    contract.model_validate(
                        {
                            "coverage": [1],
                            "claims": [
                                {
                                    "kind": "action",
                                    "text": "提交方案",
                                    "state": "assigned",
                                    "topic": "方案",
                                    "refs": [src],
                                    "fields": [
                                        {"field": "deliverable", "value": "提交方案", "refs": [src]},
                                        {"field": "scope", "value": "甲区", "refs": [src]},
                                    ],
                                }
                            ],
                        }
                    )
                )
            return validate(
                contract.model_validate(
                    {
                        "verdicts": [
                            {
                                "candidate": 1,
                                "disposition": "retain",
                                "supported_text": "提交方案",
                                "supported_fields": ["deliverable", "scope"],
                                "verified_state": "assigned",
                                "evidence": [src],
                                "emphasis": True,
                            }
                        ]
                    }
                )
            )

        self.wb.finish_summary(self.agent, work, generate(model, work))
        return mid

    def _select_and_enable(self, **extra):
        v = self.client.post("/live/v2/vaults/native-select", headers=self.nh, json={"path": str(self.vault)}).json["vault"]
        cfg = {
            "expected_epoch": v["epoch"],
            "enabled": True,
            "outputs": ["personal", "minutes"],
            "folder": "会议",
            "match_folders": ["会议", "人物"],
            "read_folders": ["会议", "人物"],
            "purposes": ["ask", "understand", "verify", "organize"],
            "ack_local_visibility": True,
            **extra,
        }
        r = self.client.put(f"/live/v2/vaults/{v['id']}", headers=self.h, json=cfg)
        self.assertEqual(200, r.status_code, r.data)
        return r.json["vault"]

    def test_d05_atomic_save_allows_r2_and_relocation_while_blocking_stranger_and_duplicate(self):
        mid = self._create_ended_meeting_with_v2()
        v = self._select_and_enable()
        vid = v["id"]
        req = {"vault_id": vid, "mode": "preview", "kinds": ["personal"]}
        p1 = self.client.post(f"/live/v2/meetings/{mid}/exports", headers=self.h, json=req)
        self.assertEqual(200, p1.status_code, p1.data)
        pub1 = self.client.post(f"/live/v2/meetings/{mid}/exports", headers=self.h, json={**req, "mode": "publish", "receipt": p1.json["receipt"]})
        self.assertEqual(200, pub1.status_code, pub1.data)
        aid = pub1.json["items"][0]["id"]
        rel_path = pub1.json["items"][0]["path"]
        orig = self.vault / rel_path
        prior_ino = orig.stat().st_ino
        original_md = orig.read_text()

        # Simulate editor atomic save (new inode, checked checkbox + user note)
        tmp_save = orig.with_name(".atomic.tmp")
        edited_text = original_md.replace("- [ ]", "- [x]", 1) + "\n用户手填补充。\n"
        tmp_save.write_text(edited_text)
        os.replace(tmp_save, orig)
        self.assertNotEqual(orig.stat().st_ino, prior_ino)
        edited_bytes = orig.read_bytes()

        # 1. Re-export unchanged source -> succeeds (unchanged, edited=True), preserves bytes
        p_same = self.client.post(f"/live/v2/meetings/{mid}/exports", headers=self.h, json=req)
        self.assertEqual(200, p_same.status_code, p_same.data)
        self.assertEqual("unchanged", p_same.json["items"][0]["state"])
        self.assertTrue(p_same.json["items"][0]["edited"])
        self.assertEqual(edited_bytes, orig.read_bytes())

        # 2. Manual /relocation for in-place atomic save requires confirm_edits=True
        rel_url = f"/live/v2/meetings/{mid}/vaults/{vid}/exports/{aid}/relocation"
        found = self.client.get(rel_url, headers=self.h).json
        self.assertEqual(1, len(found["candidates"]))
        cand = found["candidates"][0]
        self.assertTrue(cand["same_path"])
        self.assertFalse(cand["same_object"])
        self.assertEqual(409, self.client.post(rel_url, headers=self.h, json={"expected_epoch": found["epoch"], "candidate": cand["candidate"], "confirmed": True}).status_code)
        rebound = self.client.post(rel_url, headers=self.h, json={"expected_epoch": found["epoch"], "candidate": cand["candidate"], "confirmed": True, "confirm_edits": True})
        self.assertEqual(200, rebound.status_code, rebound.data)

        # Atomic save AGAIN without relocation, update meeting fact, publish r2 -> succeeds!
        tmp_save2 = orig.with_name(".atomic2.tmp")
        edited_text2 = edited_text + "二次原子保存。\n"
        tmp_save2.write_text(edited_text2)
        os.replace(tmp_save2, orig)
        edited_bytes2 = orig.read_bytes()

        act = self.client.get(f"/live/v2/meetings/{mid}/minutes?section=actions", headers=self.h).json
        fid = act["items"][0]["id"]
        self.assertEqual(
            200,
            self.client.post(
                f"/live/v2/meetings/{mid}/minutes/events",
                headers=self.h,
                json={"key": "d05-evt", "expected_revision": act["revision"], "fact_id": fid, "action": "confirm", "field": "lead", "value": "测试负责人"},
            ).status_code,
        )
        p2 = self.client.post(f"/live/v2/meetings/{mid}/exports", headers=self.h, json=req)
        self.assertEqual(200, p2.status_code, p2.data)
        pub2 = self.client.post(f"/live/v2/meetings/{mid}/exports", headers=self.h, json={**req, "mode": "publish", "receipt": p2.json["receipt"]})
        self.assertEqual(200, pub2.status_code, pub2.data)
        self.assertEqual(edited_bytes2, orig.read_bytes())
        r2_path = self.vault / pub2.json["items"][0]["path"]
        self.assertNotEqual(r2_path, orig)
        self.assertTrue(r2_path.is_file())

        # 3. Duplicate vera_id copy in a SUBFOLDER must also block export!
        sub_dir = r2_path.parent / "子目录副本"
        sub_dir.mkdir(exist_ok=True)
        dup = sub_dir / "副本重复.md"
        dup.write_bytes(r2_path.read_bytes())
        # Force inode change on r2 so atomic-save duplicate check runs
        r2_tmp = r2_path.with_name(".r2-atom.tmp")
        r2_tmp.write_bytes(r2_path.read_bytes() + b"\nedit\n")
        os.replace(r2_tmp, r2_path)
        p_dup = self.client.post(f"/live/v2/meetings/{mid}/exports", headers=self.h, json=req)
        self.assertEqual(409, p_dup.status_code)
        self.assertIn("重复页标识", p_dup.json["error"])
        dup.unlink()
        sub_dir.rmdir()

        # 4. Stranger replacement (no vera_id) must block export!
        stranger = r2_path.with_name(".stranger.tmp")
        stranger.write_text("# 陌生文件\n无 vera_id\n")
        os.replace(stranger, r2_path)
        p_stranger = self.client.post(f"/live/v2/meetings/{mid}/exports", headers=self.h, json=req)
        self.assertEqual(409, p_stranger.status_code)
        self.assertIn("库文件标识变更", p_stranger.json["error"])

    def test_d06_disconnect_and_reconnect_retains_deleted_meeting_suppression(self):
        mid = self._create_ended_meeting_with_v2(text="绝密代号松柏9912必须在甲区验收。")
        v = self._select_and_enable()
        vid = v["id"]
        req = {"vault_id": vid, "mode": "preview", "kinds": ["personal"]}
        p1 = self.client.post(f"/live/v2/meetings/{mid}/exports", headers=self.h, json=req)
        pub1 = self.client.post(f"/live/v2/meetings/{mid}/exports", headers=self.h, json={**req, "mode": "publish", "receipt": p1.json["receipt"]})
        self.assertEqual(200, pub1.status_code)
        exported_file = self.vault / pub1.json["items"][0]["path"]
        self.assertTrue(exported_file.is_file())
        exported_bytes = exported_file.read_bytes()

        # Also copy an excerpt into a separate user note to verify line tombstone
        user_note = self.vault / "人物" / "摘抄.md"
        user_note.parent.mkdir(exist_ok=True)
        for line in exported_file.read_text().splitlines():
            if "甲区" in line or "提交方案" in line:
                user_note.write_text(f"# 摘抄\n{line}\n")
                break

        # Delete meeting (forgets meeting + preserves suppression tombstones)
        self.wb.delete_meeting(self.owner, mid, mid)
        self.assertEqual(exported_bytes, exported_file.read_bytes())

        # Disconnect vault
        cur_v = self.client.get("/live/v2/vaults", headers=self.h).json["vaults"][0]
        disc = self.client.delete(f"/live/v2/vaults/{vid}", headers=self.h, json={"expected_epoch": cur_v["epoch"]})
        self.assertEqual(200, disc.status_code, disc.data)

        # Reconnect the exact same vault directory!
        v2 = self._select_and_enable()
        vid2 = v2["id"]
        self.assertNotEqual(vid, vid2)

        # All four search purposes must return 0 hits for deleted meeting content
        for purpose in ("ask", "understand", "verify", "organize"):
            sr = self.client.post(
                f"/live/v2/vaults/{vid2}/search",
                headers=self.h,
                json={"query": "提交方案", "purpose": purpose, "explicit": True},
            )
            self.assertEqual(200, sr.status_code, sr.data)
            self.assertEqual([], sr.json["results"], f"deleted content resurrected in {purpose}")
        # User's physical files on disk remain untouched
        self.assertEqual(exported_bytes, exported_file.read_bytes())

    def test_d06_disconnect_then_delete_meeting_then_reconnect_still_suppresses(self):
        mid = self._create_ended_meeting_with_v2(text="先断库再删会密词苍松8811。")
        v = self._select_and_enable()
        vid = v["id"]
        req = {"vault_id": vid, "mode": "preview", "kinds": ["personal"]}
        p1 = self.client.post(f"/live/v2/meetings/{mid}/exports", headers=self.h, json=req)
        pub1 = self.client.post(f"/live/v2/meetings/{mid}/exports", headers=self.h, json={**req, "mode": "publish", "receipt": p1.json["receipt"]})
        self.assertEqual(200, pub1.status_code)

        # 1) Disconnect vault FIRST (before deleting meeting!)
        cur_v = self.client.get("/live/v2/vaults", headers=self.h).json["vaults"][0]
        self.assertEqual(200, self.client.delete(f"/live/v2/vaults/{vid}", headers=self.h, json={"expected_epoch": cur_v["epoch"]}).status_code)

        # 2) Delete meeting AFTER disconnect
        self.wb.delete_meeting(self.owner, mid, mid)

        # 3) Reconnect same vault -> deleted meeting content MUST NOT resurrect!
        v2 = self._select_and_enable()
        for purpose in ("ask", "understand", "verify", "organize"):
            sr = self.client.post(
                f"/live/v2/vaults/{v2['id']}/search",
                headers=self.h,
                json={"query": "提交方案", "purpose": purpose, "explicit": True},
            )
            self.assertEqual(200, sr.status_code, sr.data)
            self.assertEqual([], sr.json["results"], f"resurrected after disconnect->delete->reconnect in {purpose}")

    def test_d06_legacy_grant_salt_survives_disconnect_and_reconnect(self):
        from live.obsidian_suppression import NEG, masked
        from live.obsidian_vault import GRANT

        mid = self._create_ended_meeting_with_v2(text="旧盐迁移测试词青枫7701。")
        v = self._select_and_enable()
        vid = v["id"]
        req = {"vault_id": vid, "mode": "preview", "kinds": ["personal"]}
        p1 = self.client.post(f"/live/v2/meetings/{mid}/exports", headers=self.h, json=req)
        pub1 = self.client.post(f"/live/v2/meetings/{mid}/exports", headers=self.h, json={**req, "mode": "publish", "receipt": p1.json["receipt"]})
        aid = pub1.json["items"][0]["id"]
        # Seed a legacy pre-upgrade tombstone keyed ONLY by legacy GRANT.suppression_salt
        legacy_salt = "9" * 64
        with self.wb.store.transaction() as db:
            grant = self.wb.store._get(db, GRANT, vid)
            grant["suppression_salt"] = legacy_salt
            self.wb.store._put(db, GRANT, vid, grant)
            self.wb.store._put(
                db,
                NEG,
                masked(legacy_salt, "tombstone", aid),
                {"project_id": self.owner["project_id"], "owner": self.owner["id"], "tokens": [masked(legacy_salt, "page", aid)]},
            )
        cur_v = self.client.get("/live/v2/vaults", headers=self.h).json["vaults"][0]
        self.assertEqual(200, self.client.delete(f"/live/v2/vaults/{vid}", headers=self.h, json={"expected_epoch": cur_v["epoch"]}).status_code)
        v2 = self._select_and_enable()
        sr = self.client.post(f"/live/v2/vaults/{v2['id']}/search", headers=self.h, json={"query": "提交方案", "purpose": "ask", "explicit": True})
        self.assertEqual(200, sr.status_code)
        self.assertEqual([], sr.json["results"])

    def test_d07_frontmatter_unquoted_single_quoted_bom_crlf_and_duplicate_rejection(self):
        aid = "a" * 30
        # Unquoted, single-quoted, double-quoted, BOM + CRLF all parse cleanly
        for raw in (
            f'---\nvera_id: "{aid}"\n---\nbody\n'.encode("utf-8"),
            f"---\r\nvera_id: '{aid}'\r\n---\r\nbody\r\n".encode("utf-8"),
            f"\ufeff---\r\nvera_id: {aid}\r\nvera_series: s123\r\n---\r\nbody\r\n".encode("utf-8"),
        ):
            self.assertEqual(aid, frontmatter_vera_id(raw))
            self.assertTrue(is_vera_generated_header(raw))

        # Quoted scalars with inline YAML # comments MUST still be parsed cleanly!
        for commented in (
            f'---\nvera_id: "{aid}" # obsidian comment\n---\nbody\n'.encode("utf-8"),
            f"---\r\nvera_id: '{aid}' # single quote comment\r\n---\r\nbody\r\n".encode("utf-8"),
            f"---  \r\nvera_id: {aid} # unquoted comment\r\n... \r\nbody\r\n".encode("utf-8"),
        ):
            self.assertEqual(aid, frontmatter_vera_id(commented))
            self.assertTrue(is_vera_generated_header(commented))

        # Duplicate vera_id keys: fail-closed None for POSITIVE auth, but FAIL-CLOSED True for NEGATIVE blocks!
        dup_hdr = f"---\nvera_id: {aid}\nvera_id: {'b' * 30}\n---\nbody\n".encode("utf-8")
        self.assertIsNone(frontmatter_vera_id(dup_hdr))
        self.assertEqual([aid, "b" * 30], frontmatter_all_vera_ids(dup_hdr))
        self.assertTrue(is_vera_generated_header(dup_hdr))
        denials = Denials(["salt"], set(), {"page": {aid}})
        self.assertTrue(denials.page(dup_hdr))

        # Oversized (>8KB) YAML frontmatter padding MUST NOT bypass Denials.page or is_vera_generated_header!
        padded = (f"---\nvera_id: {aid}\n" + ("pad_key: " + "x" * 100 + "\n") * 100 + "---\nbody\n").encode("utf-8")
        self.assertGreater(len(padded), 10000)
        self.assertTrue(denials.page(padded))
        self.assertTrue(is_vera_generated_header(padded))

        # Unclosed frontmatter does not authenticate positive metadata, but still blocks negative checks
        body_only = f"---\nvera_id: {aid}\nno closing delimiter\n".encode("utf-8")
        self.assertIsNone(frontmatter_vera_id(body_only))
        self.assertTrue(denials.page(body_only))

        # markdown_metadata strips inline comments and tolerates blank/comment lines in alias lists
        md_meta = markdown_metadata(
            "王甲.md",
            b"---  \r\naliases:\r\n  # comment\r\n\r\n  - '\xe7\x94\xb2\xe6\x80\xbb' # alias comment\r\norganization: \xe5\x90\x88\xe6\x88\x90\xe9\x83\xa8 # org comment\r\n... \r\nbody",
        )
        self.assertEqual(["甲总"], md_meta["aliases"])
        self.assertEqual("合成部", md_meta["organization"])

        # Denials.page must still block when Obsidian strips quotes from vera_id
        self.assertTrue(denials.page(f"\ufeff---\r\nvera_id: {aid}\r\n---\r\n正文\r\n".encode("utf-8")))

        # Entity lookup with UTF-8 BOM + CRLF + single-quoted aliases works!
        people = self.vault / "人物"
        people.mkdir(exist_ok=True)
        (people / "王甲.md").write_bytes(
            "\ufeff---\r\naliases:\r\n    - '甲总'\r\norganization: 合成部\r\n---\r\n正文。\r\n".encode("utf-8")
        )
        v = self._select_and_enable()
        ent = self.client.post(f"/live/v2/vaults/{v['id']}/entities", headers=self.h, json={"query": "甲总"})
        self.assertEqual(200, ent.status_code, ent.data)
        self.assertEqual(1, len(ent.json["candidates"]))
        self.assertEqual("人物/王甲.md", ent.json["candidates"][0]["path"])

        # verified-id succeeds even after Obsidian rewrites vera_id without quotes + CRLF
        mid = self._create_ended_meeting_with_v2()
        req = {"vault_id": v["id"], "mode": "preview", "kinds": ["personal"]}
        p1 = self.client.post(f"/live/v2/meetings/{mid}/exports", headers=self.h, json=req).json
        pub1 = self.client.post(f"/live/v2/meetings/{mid}/exports", headers=self.h, json={**req, "mode": "publish", "receipt": p1["receipt"]}).json
        exported_id = pub1["items"][0]["id"]
        exported_path = pub1["items"][0]["path"]
        fobj = self.vault / exported_path
        rewritten = fobj.read_text().replace(f'vera_id: "{exported_id}"', f"vera_id: {exported_id}").replace("\n", "\r\n")
        fobj.write_bytes(b"\xef\xbb\xbf" + rewritten.encode("utf-8"))
        cur_v = self.client.get("/live/v2/vaults", headers=self.h).json["vaults"][0]
        vr = self.client.put(
            f"/live/v2/vaults/{v['id']}/verified-id",
            headers=self.h,
            json={
                "expected_epoch": cur_v["epoch"],
                "artifact_id": exported_id,
                "confirmed_exact_page": True,
                "uri": f"obsidian://open?vault=abcdef0123456789&file={exported_path}",
            },
        )
        self.assertEqual(200, vr.status_code, vr.data)
        self.assertEqual("abcdef0123456789", vr.json["vault"]["verified_vault_id"])


class MinutesLogicAndBoundaryRemediationTests(unittest.TestCase):
    def test_d08_clause_scoped_negation_and_topic_fronted_self_acceptance(self):
        # Cross-comma negation of Li Yi must NOT kill Wang Jia's assignment
        self.assertTrue(
            permitted_role(
                "assigned",
                "王甲",
                [{"quote": "由王甲负责接口方案", "role_context": "这事不是李乙负责，最终由王甲负责接口方案。", "relation": "direct", "disputed": False}],
            )
        )
        self.assertFalse(
            permitted_role(
                "assigned",
                "李乙",
                [{"quote": "不是李乙负责", "role_context": "这事不是李乙负责，最终由王甲负责接口方案。", "relation": "direct", "disputed": False}],
            )
        )
        self.assertTrue(
            permitted_role(
                "assigned",
                "王甲",
                [{"quote": "请王甲负责", "role_context": "待定事项先放一下，接口联调请王甲负责。", "relation": "direct", "disputed": False}],
            )
        )
        # Adjacent hedge (anywhere in prior clause), subject-led negation, or cross-comma question still blocks
        for bad_ctx in (
            "我建议，由王甲负责。",
            "我建议下周，由王甲负责。",
            "如果明天客户签字，由王甲负责交付。",
            "据说这个项目，由王甲负责。",
            "由王甲负责，但还没定。",
            "由王甲负责，但他还没同意。",
            "由王甲负责接口，大家看行吗？",
        ):
            self.assertFalse(
                permitted_role(
                    "assigned",
                    "王甲",
                    [{"quote": "由王甲负责", "role_context": bad_ctx, "relation": "direct", "disputed": False}],
                ),
                bad_ctx,
            )

        # Self-acceptance: topic-fronted “下午乙组会我来约。” & benign phrases “没问题/其他/不同” & short “我来组织。”
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        init(db)
        m = {"id": "m1", "project_id": "p1"}

        cases = [
            ("下午乙组会我来约。", {"deliverable": "下午乙组会"}, "张丙", "张丙"),
            ("没问题，下午乙组会我来约。", {"deliverable": "下午乙组会"}, "张丙", "张丙"),
            ("其他模块的文档我来整理。", {"deliverable": "文档"}, "张丙", "张丙"),
            ("不同区域的方案我来汇总。", {"deliverable": "方案"}, "张丙", "张丙"),
            ("周四评审材料我来准备。", {"deliverable": "评审材料"}, "本人", "本人"),
            ("下午乙组会我来约。", {}, "张丙", "张丙"),
            ("我来组织。", {"deliverable": "乙组会"}, "乙", "乙"),
            ("下午乙组会不是我来约。", {"deliverable": "下午乙组会"}, "张丙", None),
            ("你牵头，明天把方案给我。", {"deliverable": "方案"}, "本人", None),
        ]
        for idx, (quote, fields, speaker, expected) in enumerate(cases, start=1):
            fact = {
                "id": f"f{idx}",
                "kind": "action",
                "fields": fields,
                "roles": {},
                "source_refs": [{"quote": quote, "relation": "direct", "confirmed_speaker": speaker}],
            }
            out = apply_events(db, m, "r1", [deepcopy(fact)], "owner")[0]
            self.assertEqual(expected, out["roles"].get("accepted"), quote)

        # connect_actions() also recognizes topic-fronted first-person acceptance as unresolved_reference
        connected = connect_actions(
            [
                {
                    "id": "fa-1",
                    "kind": "action",
                    "fields": {"deliverable": "下午乙组会"},
                    "roles": {},
                    "field_sources": {},
                    "source_refs": [{"segment_id": "s1", "revision": 1, "start": 0, "end": 9, "quote": "下午乙组会我来约。", "relation": "direct"}],
                }
            ]
        )
        self.assertTrue(
            any(rc["role"] == "accepted" and rc["state"] == "unresolved_reference" for rc in connected[0]["role_claims"])
        )

    def test_d09_duplicate_quotes_overlapping_chunks_and_confirmed_speaker_projection(self):
        # 1. Duplicate short phrase in same span does not crash, and occurrence=2 locates exact 2nd range
        seg = [{"id": "s1", "revision": 1, "text": "周五提交报告，大家注意周五提交报告。"}]
        cat = catalog(seg)
        r1 = bind(Quote(span=1, quote="周五提交报告"), cat, {1})
        r2 = bind(Quote(span=1, quote="周五提交报告", occurrence=2), cat, {1})
        self.assertEqual((0, 6), (r1["start"], r1["end"]))
        self.assertEqual((11, 17), (r2["start"], r2["end"]))
        with self.assertRaises(ValueError):
            bind(Quote(span=1, quote="周五提交报告", occurrence=3), cat, {1})

        # Un-disambiguated duplicate role quote containing a negated occurrence is still rejected
        seg_neg = [{"id": "s2", "revision": 1, "text": "不是由王甲负责。最后由王甲负责。"}]
        cat_neg = catalog(seg_neg)
        claim = Claim(
            kind="action",
            text="负责",
            topic="t",
            refs=[Quote(span=1, quote="由王甲负责", occurrence=2)],
            fields=[{"field": "assigned", "value": "王甲", "refs": [Quote(span=1, quote="由王甲负责")]}],
        )
        verdict = Verdict(
            candidate=1,
            disposition="retain",
            supported_fields=["assigned"],
            supported_text="负责",
            verified_state="assigned",
            evidence=[Quote(span=1, quote="由王甲负责", occurrence=2)],
        )
        f_ambig = make_facts([claim], [(verdict, {1})], cat_neg, "m")[0]
        self.assertNotIn("assigned", f_ambig["roles"])
        # Explicit occurrence=2 pinpoints the non-negated sentence and succeeds
        claim2 = Claim(
            kind="action",
            text="负责",
            topic="t",
            refs=[Quote(span=1, quote="由王甲负责", occurrence=2)],
            fields=[{"field": "assigned", "value": "王甲", "refs": [Quote(span=1, quote="由王甲负责", occurrence=2)]}],
        )
        f_exact = make_facts([claim2], [(verdict, {1})], cat_neg, "m")[0]
        self.assertEqual("王甲", f_exact["roles"].get("assigned"))

        # 2. >1100 char segment with phrase crossing the 1100-char boundary stays intact in a chunk
        boundary_phrase = "跨边界核心交付结论必须在周五前完成"
        long_text = ("甲" * 1090) + boundary_phrase + ("乙" * 300)
        long_cat = catalog([{"id": "long1", "revision": 1, "text": long_text}])
        self.assertGreaterEqual(len(long_cat), 2)
        matching_spans = [k for k, item in long_cat.items() if boundary_phrase in item["text"]]
        self.assertTrue(matching_spans, "boundary phrase lost across 1100-char split")
        bound = bind(Quote(span=matching_spans[0], quote=boundary_phrase), long_cat, set(long_cat))
        self.assertEqual(boundary_phrase, long_text[bound["start"] : bound["end"]])

        # 3. Confirmed speaker projection strictly enforces settings, enabled, basis, acoustic_revision, profile status,
        # real transcript.retracted, and NEVER leaks private local speaker names into shared 03-会议纪要-阅读版!
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        app = create_app(
            Path(tmp.name) / "state.sqlite3",
            {"TESTING": True, "WORKBENCH_ROOT": Path(tmp.name) / "out", "WORKBENCH_CAPABILITIES": {"minutes_v2": True}},
        )
        wb = app.extensions["workbench"]
        self.addCleanup(wb.store.close)
        wb.store.seed(fixture=True)
        owner = wb.store.authenticate("fixture-owner-0")
        mid = wb.create(owner, NewMeeting(title="说话人衔接", data_scope="synthetic"))["id"]
        wb.utterance(owner, mid, Utterance(text="下午乙组会我来约。", segment_id="seg-a"))
        wb.utterance(owner, mid, Utterance(text="下周材料我来准备。", segment_id="seg-b"))
        wb.control(owner, mid, "end")
        seg_a_id = f"manual:{owner['id']}:seg-a"
        seg_b_id = f"manual:{owner['id']}:seg-b"

        with wb.store.transaction() as db:
            m = wb.store._get(db, "wb_meeting", mid)
            # Give seg-a a valid audio window so _segment_basis matches production SpeakerLocal
            seg_a = wb.store._get(db, "wb_segment", f"{mid}:{seg_a_id}")
            seg_a.update(capture_epoch="ep1", source="microphone", audio_start_ms=1000, audio_end_ms=4500, acoustic_revision=1)
            wb.store._put(db, "wb_segment", f"{mid}:{seg_a_id}", seg_a)
            basis_a = ["ep1", "microphone", 1000, 4500]
            wb.store._put(db, "wb_voice_local_settings", "default", {"enabled": True, "version": 1})
            wb.store._put(
                db,
                "wb_voice_local_profile",
                "prof-1",
                {"project_id": m["project_id"], "owner_id": owner["id"], "display_name": "张丙", "state": "active", "version": 1},
            )
            wb.store._put(
                db,
                "wb_voice_local_meeting",
                mid,
                {
                    "project_id": m["project_id"],
                    "owner_id": owner["id"],
                    "enabled": True,
                    "segments": {},
                    "confirmed_segments": {
                        seg_a_id: {"display_name": "张丙", "profile_id": "prof-1", "basis": basis_a, "acoustic_revision": 1}
                    },
                    "segment_overrides": {},
                    "legacy_review_segments": {},
                    "group_suggestions": {"g1": {"suggested_name": "未确认猜想"}},
                },
            )
            facts = [
                {
                    "id": "fa",
                    "kind": "action",
                    "text": "下午乙组会",
                    "status": "assigned",
                    "fields": {"deliverable": "下午乙组会"},
                    "roles": {},
                    "source_refs": [{"segment_id": seg_a_id, "revision": 1, "quote": "下午乙组会我来约。", "relation": "direct"}],
                },
                {
                    "id": "fb",
                    "kind": "action",
                    "text": "下周材料",
                    "status": "assigned",
                    "fields": {"deliverable": "材料"},
                    "roles": {},
                    "source_refs": [{"segment_id": seg_b_id, "revision": 1, "quote": "下周材料我来准备。", "relation": "direct"}],
                },
            ]
            # Owner-local view projects confirmed speaker on seg-a only
            res = apply_events(db, m, "run1", deepcopy(facts), owner["id"], wb=wb, include_local_speakers=True)
            self.assertEqual("张丙", res[0]["source_refs"][0].get("confirmed_speaker"))
            self.assertEqual("张丙", res[0]["roles"].get("accepted"))
            self.assertIsNone(res[1]["source_refs"][0].get("confirmed_speaker"))
            self.assertNotIn("accepted", res[1]["roles"])

            # Shared 03 rendering (include_local_speakers=False) MUST NOT leak local speaker name!
            shared = apply_events(db, m, "run1", deepcopy(facts), owner["id"], wb=wb, include_local_speakers=False)
            self.assertIsNone(shared[0]["source_refs"][0].get("confirmed_speaker"))
            self.assertNotIn("accepted", shared[0]["roles"])
            md_03 = render({"revision": 1, "title": "合成", "sections": {"actions": shared}})
            self.assertNotIn("张丙", md_03)

            # Disabling global speaker settings blocks projection immediately
            wb.store._put(db, "wb_voice_local_settings", "default", {"enabled": False, "version": 2})
            res_off = apply_events(db, m, "run1", deepcopy(facts), owner["id"], wb=wb, include_local_speakers=True)
            self.assertIsNone(res_off[0]["source_refs"][0].get("confirmed_speaker"))
            wb.store._put(db, "wb_voice_local_settings", "default", {"enabled": True, "version": 3})

            # Forgotten profile blocks projection immediately
            wb.store._put(
                db,
                "wb_voice_local_profile",
                "prof-1",
                {"project_id": m["project_id"], "owner_id": owner["id"], "display_name": "张丙", "state": "forgotten", "version": 2},
            )
            res_fg = apply_events(db, m, "run1", deepcopy(facts), owner["id"], wb=wb, include_local_speakers=True)
            self.assertIsNone(res_fg[0]["source_refs"][0].get("confirmed_speaker"))
            wb.store._put(
                db,
                "wb_voice_local_profile",
                "prof-1",
                {"project_id": m["project_id"], "owner_id": owner["id"], "display_name": "张丙", "state": "active", "version": 3},
            )

            # Acoustic revision drift invalidates stale confirmation
            seg_a["acoustic_revision"] = 2
            wb.store._put(db, "wb_segment", f"{mid}:{seg_a_id}", seg_a)
            res_drift = apply_events(db, m, "run1", deepcopy(facts), owner["id"], wb=wb, include_local_speakers=True)
            self.assertIsNone(res_drift[0]["source_refs"][0].get("confirmed_speaker"))
            seg_a["acoustic_revision"] = 1
            wb.store._put(db, "wb_segment", f"{mid}:{seg_a_id}", seg_a)

            # Real Vera retraction (type='transcript.retracted') invalidates immediately
            seg_a["type"] = "transcript.retracted"
            wb.store._put(db, "wb_segment", f"{mid}:{seg_a_id}", seg_a)
            res2 = apply_events(db, m, "run1", deepcopy(facts), owner["id"], wb=wb, include_local_speakers=True)
            self.assertIsNone(res2[0]["source_refs"][0].get("confirmed_speaker"))
            self.assertNotIn("accepted", res2[0]["roles"])

    def test_d10_loopback_enforced_on_all_minutes_routes_and_200k_note_with_chinese_413(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        app = create_app(
            Path(tmp.name) / "state.sqlite3",
            {
                "TESTING": True,
                "WORKBENCH_ROOT": Path(tmp.name) / "out",
                "WORKBENCH_CAPABILITIES": {"minutes_v2": True},
            },
        )
        wb = app.extensions["workbench"]
        self.addCleanup(wb.store.close)
        wb.store.seed(fixture=True)
        owner = wb.store.authenticate("fixture-owner-0")
        mid = wb.create(owner, NewMeeting(title="边界验证", data_scope="synthetic"))["id"]
        wb.utterance(owner, mid, Utterance(text="合成发言。", segment_id="s1"))
        wb.control(owner, mid, "end")
        h = {"Authorization": "Bearer fixture-owner-0"}
        c = app.test_client()

        # Non-loopback REMOTE_ADDR must be rejected with 403 on ALL minutes & personal routes
        remote = {"REMOTE_ADDR": "192.168.1.50"}
        for method, path, body in (
            ("GET", f"/live/v2/meetings/{mid}/minutes?section=materials", None),
            ("GET", f"/live/v2/meetings/{mid}/minutes/search?q=合成", None),
            ("GET", f"/live/v2/meetings/{mid}/minutes/budget", None),
            ("PUT", f"/live/v2/meetings/{mid}/minutes/budget", {"expected_revision": 0, "currency": "CNY"}),
            ("GET", f"/live/v2/meetings/{mid}/personal-brief", None),
            ("GET", f"/live/v2/meetings/{mid}/personal-notes", None),
            ("PUT", f"/live/v2/meetings/{mid}/personal-notes/n1", {"text": "远程", "expected_revision": 0}),
            ("DELETE", f"/live/v2/meetings/{mid}/personal-notes/n1", {"expected_revision": 1}),
            ("POST", f"/live/v2/meetings/{mid}/minutes/runs", {}),
            ("POST", f"/live/v2/meetings/{mid}/minutes/events", {"key": "e1"}),
        ):
            r = c.open(path, method=method, headers=h, json=body, environ_base=remote)
            self.assertEqual(403, r.status_code, f"{method} {path} leaked to non-loopback: {r.data}")

        # 24,000 CJK chars (previously failed with 413) & 200,000 CJK chars BOTH save cleanly on loopback
        r24 = c.put(
            f"/live/v2/meetings/{mid}/personal-notes/n24k",
            headers=h,
            json={"text": "记" * 24000, "expected_revision": 0},
        )
        self.assertEqual(200, r24.status_code, r24.data)

        r200 = c.put(
            f"/live/v2/meetings/{mid}/personal-notes/n200k",
            headers=h,
            data=json.dumps({"text": "汉" * 200000, "expected_revision": 0}, ensure_ascii=False).encode("utf-8"),
            content_type="application/json",
        )
        self.assertEqual(200, r200.status_code, r200.data)

        # >200,000 chars within HTTP limit returns clear Chinese 400
        r_over_chars = c.put(
            f"/live/v2/meetings/{mid}/personal-notes/nover",
            headers=h,
            data=json.dumps({"text": "汉" * 200001, "expected_revision": 0}, ensure_ascii=False).encode("utf-8"),
            content_type="application/json",
        )
        self.assertEqual(400, r_over_chars.status_code)
        self.assertIn("200,000", r_over_chars.json["error"])

        # >1.5 MiB HTTP payload returns Chinese 413 (no raw English Werkzeug description!)
        r413 = c.put(
            f"/live/v2/meetings/{mid}/personal-notes/nhuge",
            headers=h,
            data=json.dumps({"text": "a" * (1600 * 1024), "expected_revision": 0}).encode("utf-8"),
            content_type="application/json",
        )
        self.assertEqual(413, r413.status_code)
        self.assertIn("超过本机允许上限", r413.json["error"])
        self.assertNotIn("exceeds the capacity limit", r413.json["error"])


class Round36ReviewClosureTests(unittest.TestCase):
    """Adversarial regression suite closing all Round 3.5 review P1/P2 findings."""

    def test_p1_d02_cross_process_advance_and_deleted_witness_never_blind_overwrite(self):
        with tempfile.TemporaryDirectory(prefix="vera-r36-d02-") as td:
            root = Path(td).resolve()
            db_path = root / "state" / "workbench.sqlite3"
            app_a = create_app(
                db_path,
                {
                    "TESTING": False,
                    "WORKBENCH_ROOT": root / "out",
                    "WORKBENCH_CAPABILITIES": {"minutes_v2": True},
                },
            )
            wb_a = app_a.extensions["workbench"]
            self.addCleanup(wb_a.store.close)
            wb_a.store.seed(fixture=True)
            owner = wb_a.store.authenticate("fixture-owner-0")
            mid = wb_a.create(owner, NewMeeting(title="跨进程结算测试", data_scope="synthetic"))["id"]
            wb_a.utterance(owner, mid, Utterance(text="合成发言。", segment_id="s1"))
            fence_a = wb_a.store._minutes_restore_fence
            h = {"Authorization": "Bearer fixture-owner-0"}
            client_a = app_a.test_client()

            # Simulate Process A Phase 2 transient ENOSPC -> disk stays (T0, T1), _unsettled_after = T1
            orig_write = fence_a._write_state
            calls = {"n": 0}

            def fail_phase2(folder, committed, pending=None):
                calls["n"] += 1
                if pending is None:
                    raise OSError(errno.ENOSPC, "No space left on device")
                return orig_write(folder, committed, pending)

            with patch.object(fence_a, "_write_state", side_effect=fail_phase2):
                r503 = client_a.put(
                    f"/live/v2/meetings/{mid}/personal-notes/n1",
                    headers=h,
                    json={"text": "进程A写入", "expected_revision": 0},
                )
            self.assertEqual(503, r503.status_code)
            self.assertIsNotNone(fence_a._unsettled_after)
            t1 = fence_a._unsettled_after

            # Process B opens same store and legitimately advances T1 -> T2 (disk becomes single T2)
            app_b = create_app(
                db_path,
                {
                    "TESTING": False,
                    "WORKBENCH_ROOT": root / "out",
                    "WORKBENCH_CAPABILITIES": {"minutes_v2": True},
                },
            )
            wb_b = app_b.extensions["workbench"]
            self.addCleanup(wb_b.store.close)
            client_b = app_b.test_client()
            r_b = client_b.put(
                f"/live/v2/meetings/{mid}/personal-notes/n2",
                headers=h,
                json={"text": "进程B推进", "expected_revision": 0},
            )
            self.assertEqual(200, r_b.status_code, r_b.data)
            fence_b = wb_b.store._minutes_restore_fence
            with fence_b._directory() as folder:
                t2, pending_after_b = fence_b._read_state(folder)
            self.assertIsNone(pending_after_b)
            self.assertNotEqual(t1, t2)

            # Process A next read MUST succeed 200 and MUST NOT overwrite disk T2 back to stale T1
            r_a = client_a.get(f"/live/v2/meetings/{mid}/personal-notes", headers=h)
            self.assertEqual(200, r_a.status_code, r_a.data)
            self.assertIsNone(fence_a._unsettled_after)
            with fence_b._directory() as folder:
                disk_tok, disk_pending = fence_b._read_state(folder)
            self.assertEqual(t2, disk_tok)
            self.assertIsNone(disk_pending)
            # Process B also still reads cleanly (no permanent 409 bricking)
            self.assertEqual(200, client_b.get(f"/live/v2/meetings/{mid}/personal-notes", headers=h).status_code)

            # Second scenario: external witness deletion while _unsettled_after is set MUST 409, never recreate
            with patch.object(fence_a, "_write_state", side_effect=fail_phase2):
                r503_2 = client_a.put(
                    f"/live/v2/meetings/{mid}/personal-notes/n3",
                    headers=h,
                    json={"text": "待结算", "expected_revision": 0},
                )
            self.assertEqual(503, r503_2.status_code)
            self.assertIsNotNone(fence_a._unsettled_after)
            wfile = fence_a.authority / fence_a.file_name
            self.assertTrue(wfile.is_file())
            wfile.unlink()
            r409 = client_a.get(f"/live/v2/meetings/{mid}/personal-notes", headers=h)
            self.assertEqual(409, r409.status_code)
            self.assertFalse(wfile.exists(), "deleted witness must never be recreated on retry")

    def test_p1_d04_v3_triggers_cover_acoustic_revision_original_source_and_voice_profile(self):
        with tempfile.TemporaryDirectory(prefix="vera-r36-d04-") as td:
            root = Path(td).resolve()
            db_path = root / "state" / "workbench.sqlite3"
            app = create_app(
                db_path,
                {
                    "TESTING": False,
                    "WORKBENCH_ROOT": root / "out",
                    "WORKBENCH_CAPABILITIES": {"minutes_v2": True},
                },
            )
            wb = app.extensions["workbench"]
            self.addCleanup(wb.store.close)
            wb.store.seed(fixture=True)
            owner = wb.store.authenticate("fixture-owner-0")
            mid = wb.create(owner, NewMeeting(title="触发器V3验证", data_scope="synthetic"))["id"]
            fence = wb.store._minutes_restore_fence

            def cur_tok():
                with wb.store.read_transaction() as db:
                    return fence.token(db)

            seg_key = f"{mid}:seg-v3"
            with wb.store.transaction() as db:
                wb.store._put(
                    db,
                    "wb_segment",
                    seg_key,
                    {
                        "id": "seg-v3",
                        "segment_id": "seg-v3",
                        "meeting_id": mid,
                        "type": "transcript.final",
                        "revision": 1,
                        "text": "合成原话",
                        "capture_epoch": "ep1",
                        "source": "microphone",
                        "original_source": "microphone",
                        "audio_start_ms": 0,
                        "audio_end_ms": 1000,
                        "acoustic_revision": 1,
                    },
                )
            tok0 = cur_tok()
            # 1) Updating acoustic_revision rotates witness token
            with wb.store.transaction() as db:
                seg = wb.store._get(db, "wb_segment", seg_key)
                seg["acoustic_revision"] = 2
                wb.store._put(db, "wb_segment", seg_key, seg)
            tok1 = cur_tok()
            self.assertNotEqual(tok0, tok1)

            # 2) Updating original_source rotates witness token
            with wb.store.transaction() as db:
                seg = wb.store._get(db, "wb_segment", seg_key)
                seg["original_source"] = "system"
                wb.store._put(db, "wb_segment", seg_key, seg)
            tok2 = cur_tok()
            self.assertNotEqual(tok1, tok2)

            # 3) Inserting & updating wb_voice_local_profile rotates witness token (blocks single-DB rollback)
            with wb.store.transaction() as db:
                wb.store._put(
                    db,
                    "wb_voice_local_profile",
                    "prof-v3",
                    {"project_id": owner["project_id"], "owner_id": owner["id"], "display_name": "旧名", "state": "active"},
                )
            tok3 = cur_tok()
            self.assertNotEqual(tok2, tok3)
            ck = sqlite3.connect(db_path)
            try:
                ck.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                ck.close()
            backup_db = root / "old_profile.sqlite3"
            shutil.copy2(db_path, backup_db)

            with wb.store.transaction() as db:
                prof = wb.store._get(db, "wb_voice_local_profile", "prof-v3")
                prof["display_name"] = "新名"
                wb.store._put(db, "wb_voice_local_profile", "prof-v3", prof)
            tok4 = cur_tok()
            self.assertNotEqual(tok3, tok4)

            # Single-DB rollback to pre-rename snapshot must be rejected with 409
            wb.store.close()
            for suf in ("-wal", "-shm"):
                p = Path(str(db_path) + suf)
                if p.exists():
                    p.unlink()
            shutil.copy2(backup_db, db_path)
            app2 = create_app(
                db_path,
                {
                    "TESTING": False,
                    "WORKBENCH_ROOT": root / "out",
                    "WORKBENCH_CAPABILITIES": {"minutes_v2": True},
                },
            )
            wb2 = app2.extensions["workbench"]
            self.addCleanup(wb2.store.close)
            r = app2.test_client().get(
                f"/live/v2/meetings/{mid}/personal-notes",
                headers={"Authorization": "Bearer fixture-owner-0"},
            )
            self.assertEqual(409, r.status_code)

    def test_p1_d05_duplicate_vera_series_and_duplicate_vera_id_subfolder_copy_blocked(self):
        with tempfile.TemporaryDirectory(prefix="vera-r36-d05-") as td:
            root = Path(td).resolve()
            app = create_app(
                root / "state" / "state.sqlite3",
                {
                    "TESTING": True,
                    "WORKBENCH_ROOT": root / "out",
                    "WORKBENCH_CAPABILITIES": {"minutes_v2": True},
                },
            )
            wb = app.extensions["workbench"]
            self.addCleanup(wb.store.close)
            wb.store.seed(fixture=True)
            owner = wb.store.authenticate("fixture-owner-0")
            mid = wb.create(owner, NewMeeting(title="重复键拦截", data_scope="synthetic"))["id"]
            wb.utterance(owner, mid, Utterance(text="合成发言。", segment_id="s1"))
            wb.control(owner, mid, "end")
            h = {"Authorization": "Bearer fixture-owner-0"}
            c = app.test_client()
            c.put(
                f"/live/v2/meetings/{mid}/personal-notes/n1",
                headers=h,
                json={"text": "合成手记内容", "expected_revision": 0},
            )

            vroot = root / "vault"
            (vroot / ".obsidian").mkdir(parents=True)
            (vroot / "Vera" / "sub").mkdir(parents=True)
            svc = wb.obsidian
            vid = svc.select(owner, str(vroot))["id"]
            ep = svc.list(owner)["vaults"][0]["epoch"]
            svc.configure(
                owner,
                vid,
                {
                    "expected_epoch": ep,
                    "enabled": True,
                    "outputs": ["note"],
                    "folder": "Vera",
                    "match_folders": ["Vera"],
                    "ack_local_visibility": True,
                },
            )
            prev_exp = c.post(
                f"/live/v2/meetings/{mid}/exports",
                headers=h,
                json={"vault_id": vid, "kinds": ["note"], "mode": "preview"},
            )
            self.assertEqual(200, prev_exp.status_code, prev_exp.data)
            exp = c.post(
                f"/live/v2/meetings/{mid}/exports",
                headers=h,
                json={
                    "vault_id": vid,
                    "kinds": ["note"],
                    "mode": "publish",
                    "receipt": prev_exp.json["receipt"],
                },
            )
            self.assertEqual(200, exp.status_code, exp.data)
            with wb.store.read_transaction() as db:
                arts = [a for a in wb.store._all(db, "wb_obsidian_artifact") if a["meeting_id"] == mid]
            self.assertEqual(1, len(arts))
            aid, rel_path = arts[0]["id"], arts[0]["path"]
            target = vroot / rel_path
            original_bytes = target.read_bytes()

            # 1) Atomic save with DUPLICATE vera_series keys must fail-closed with 409 (not fail-open!)
            dup_series = (
                f"---\nvera_id: {aid}\nvera_series: wrong1\nvera_series: wrong2\n---\n# 篡改\n"
            ).encode("utf-8")
            tmp_f = target.with_name(target.name + ".tmp")
            tmp_f.write_bytes(dup_series)
            os.replace(tmp_f, target)

            with wb.store.read_transaction() as db:
                v = wb.store._get(db, "wb_obsidian_grant", vid)
                rec = wb.store._get(db, "wb_obsidian_artifact", aid)
            with self.assertRaises(LiveError) as ctx_s:
                svc._file_state(v, rec)
            self.assertEqual(409, ctx_s.exception.status)

            # Relocation POST on same duplicate-vera_series file must also fail 409
            rel_get = c.get(
                f"/live/v2/meetings/{mid}/vaults/{vid}/exports/{aid}/relocation",
                headers=h,
            )
            self.assertEqual(200, rel_get.status_code)
            if rel_get.json["candidates"]:
                cand = rel_get.json["candidates"][0]["candidate"]
                rel_post = c.post(
                    f"/live/v2/meetings/{mid}/vaults/{vid}/exports/{aid}/relocation",
                    headers=h,
                    json={
                        "expected_epoch": rel_get.json["epoch"],
                        "candidate": cand,
                        "confirmed": True,
                        "confirm_edits": True,
                    },
                )
                self.assertEqual(409, rel_post.status_code)

            # 2) Restore clean atomic-saved target, then place a subfolder copy with DUPLICATE vera_id lines
            tmp_f.write_bytes(original_bytes + "\n- 用户补充\n".encode("utf-8"))
            os.replace(tmp_f, target)
            dup_copy = vroot / "Vera" / "sub" / "copy.md"
            dup_copy.write_bytes(
                f"---\nvera_id: {aid}\nvera_id: other-id\n---\n副本\n".encode("utf-8")
            )
            with self.assertRaises(LiveError) as ctx_dup:
                svc._file_state(v, rec)
            self.assertEqual(409, ctx_dup.exception.status)

            # Relocation GET sees >1 conflicting candidate; POST refuses with 409
            rel_get2 = c.get(
                f"/live/v2/meetings/{mid}/vaults/{vid}/exports/{aid}/relocation",
                headers=h,
            )
            self.assertEqual(200, rel_get2.status_code)
            self.assertGreaterEqual(len(rel_get2.json["candidates"]), 2)
            valid_cands = [x for x in rel_get2.json["candidates"] if x.get("candidate")]
            if valid_cands:
                rel_post2 = c.post(
                    f"/live/v2/meetings/{mid}/vaults/{vid}/exports/{aid}/relocation",
                    headers=h,
                    json={
                        "expected_epoch": rel_get2.json["epoch"],
                        "candidate": valid_cands[0]["candidate"],
                        "confirmed": True,
                        "confirm_edits": True,
                    },
                )
                self.assertEqual(409, rel_post2.status_code)

    def test_p1_d09_source1_speaker_attribution_wired_and_shared_vault_hides_local_speakers(self):
        with tempfile.TemporaryDirectory(prefix="vera-r36-d09-") as td:
            fixture = Path(td).resolve()
            folder = fixture / "app"
            app = create_app(
                folder / "state" / "state.sqlite3",
                {
                    "TESTING": True,
                    "WORKBENCH_SPEAKER_ATTRIBUTION_TEST": True,
                    "WORKBENCH_SPEAKER_AUTHORITY_ROOT": fixture / "sp-authority",
                    "WORKBENCH_SPEAKER_BACKUP_ROOT": folder,
                    "WORKBENCH_SPEAKER_READING_ROOT": fixture / "managed-reading",
                    "WORKBENCH_SPEAKER_TEST_TOKEN": "synthetic-speaker-host-token",
                    "WORKBENCH_SPEAKER_VAULT_TEST_TOKEN": "synthetic-vault-host-token",
                    "WORKBENCH_SPEECH_TOKEN": "synthetic-speech-token",
                    "WORKBENCH_ROOT": folder / "meetings",
                    "WORKBENCH_SETTINGS_PATH": folder / "providers.json",
                    "WORKBENCH_CAPABILITIES": {"audio_enabled": True, "minutes_v2": True},
                },
            )
            wb = app.extensions["workbench"]
            self.addCleanup(wb.store.close)
            self.assertIsNotNone(getattr(wb, "speaker_attribution", None))
            self.assertIs(wb.speaker_attribution, app.extensions["speaker_attribution_synthetic"])

            actors = wb.store.seed(fixture=True)["members"]
            owner = wb.store.authenticate(actors[0]["token"])
            c = app.test_client()
            h_owner = {"Authorization": "Bearer " + actors[0]["token"]}
            h_agent = {"Authorization": "Bearer " + actors[-1]["token"]}
            h_native = {**h_agent, "X-Vera-Speaker-Token": "synthetic-speaker-host-token"}
            h_speech = {**h_agent, "X-ZSJH-Speech-Token": "synthetic-speech-token"}

            mid = wb.create(owner, NewMeeting(title="源一说话人接线验证", data_scope="synthetic"))["id"]
            base = f"/live/v2/meetings/{mid}"
            route = f"{base}/speaker-attribution/"
            internal = f"/internal{base}/speaker-attribution/"
            self.assertEqual(
                200,
                c.post(route + "permissions", json={"expected_version": 0, "enabled": True}, headers=h_owner).status_code,
            )
            self.assertEqual(
                200,
                c.post(
                    "/internal" + base + "/recordings",
                    json={
                        "recording_id": "ep1",
                        "sources": ["microphone"],
                        "settings_revision": wb.provider_settings.current.revision,
                    },
                    headers=h_speech,
                ).status_code,
            )
            scope = {"source": "microphone", "capture_epoch": "ep1", "stream_id": "microphone-ep1", "authorization_version": 1}
            lease = c.post(internal + "session", json=scope, headers=h_native).json["lease"]
            ev_payload = {
                "source": "microphone",
                "capture_epoch": "ep1",
                "stream_id": "microphone-ep1",
                "meeting_id": mid,
                "seq": 1,
                "audio_start_ms": 0,
                "audio_end_ms": 1500,
                "type": "transcript.final",
                "occurred_at": "2026-12-23T09:00:00Z",
                "segment_id": "s1",
                "revision": 1,
                "text": "下午乙组会我来约。",
            }
            self.assertEqual(200, c.post("/internal" + base + "/audio-events", json=ev_payload, headers=h_agent).status_code)
            self.assertEqual(
                200,
                c.post(
                    internal + "window",
                    json={
                        **scope,
                        "lease": lease,
                        "window_number": 1,
                        "start_ms": 0,
                        "end_ms": 1500,
                        "intervals": [{"quality": "speech", "anonymous_group": "g1", "start_ms": 0, "end_ms": 1500}],
                    },
                    headers=h_native,
                ).status_code,
            )
            ref = {"segment_id": "ep1:microphone-ep1:s1", "revision": 1}
            prev = c.post(route + "preview", json={"refs": [ref], "display_name": "源一赵丁", "action": "label"}, headers=h_owner)
            self.assertEqual(200, prev.status_code, prev.data)
            self.assertEqual(
                200,
                c.post(route + "apply", json={"preview_id": prev.json["preview_id"], "operation_id": "op-s1-000000000001"}, headers=h_owner).status_code,
            )

            # Seed Source 2 with a different name to verify Source 1 NEVER falls through on revocation!
            with wb.store.transaction() as db:
                m = wb.store._get(db, "wb_meeting", mid)
                wb.store._put(db, "wb_voice_local_settings", "default", {"enabled": True, "version": 1})
                wb.store._put(
                    db,
                    "wb_voice_local_meeting",
                    mid,
                    {
                        "project_id": m["project_id"],
                        "owner_id": owner["id"],
                        "enabled": True,
                        "confirmed_segments": {
                            ref["segment_id"]: {
                                "display_name": "不应回退到源二",
                                "basis": ["ep1", "microphone", 0, 1500],
                                "acoustic_revision": 0,
                            }
                        },
                        "segment_overrides": {},
                        "segments": {},
                        "legacy_review_segments": {},
                        "legacy_review_groups": {},
                        "group_suggestions": {},
                        "group_labels": {},
                    },
                )

            facts = [
                {
                    "id": "f-s1",
                    "kind": "action",
                    "topic": "例会",
                    "text": "约下午乙组会",
                    "status": "assigned",
                    "emphasized": False,
                    "mentions": 1,
                    "fields": {"deliverable": "下午乙组会"},
                    "roles": {},
                    "source_refs": [{**ref, "quote": "下午乙组会我来约。", "relation": "direct", "start": 0, "end": 9, "disputed": False}],
                }
            ]
            # 1) Active Source 1 projects confirmed speaker "源一赵丁"
            with wb.store.read_transaction() as db:
                m = wb.store._get(db, "wb_meeting", mid)
                res = apply_events(db, m, "run1", deepcopy(facts), owner["id"], wb=wb, include_local_speakers=True)
            self.assertEqual("源一赵丁", res[0]["source_refs"][0].get("confirmed_speaker"))
            self.assertEqual("源一赵丁", res[0]["roles"].get("accepted"))

            # 2) Shared Obsidian vault projection suppresses local speaker names
            svc = wb.obsidian
            proj_personal = svc._project_minutes(owner, mid, {"shared": False})
            proj_shared = svc._project_minutes(owner, mid, {"shared": True})
            self.assertIsInstance(proj_personal, dict)
            self.assertIsInstance(proj_shared, dict)

            # Directly verify shared vs personal via project callback on a persisted run
            from live.minutes_service import snapshot as minutes_snapshot

            with wb.store.transaction() as db:
                m_cur = wb.store._get(db, "wb_meeting", mid)
                snap_hash = minutes_snapshot(wb, db, m_cur)[2]
                db.execute(
                    "INSERT INTO wb_minutes_run VALUES(?,?,?,?,?,?)",
                    (owner["project_id"], mid, "run1", snap_hash, encode({"expected": 1, "extract": 1, "review": 1}), 1.0),
                )
                db.execute(
                    "INSERT INTO wb_minutes_head VALUES(?,?,?,?)",
                    (owner["project_id"], mid, "run1", 1),
                )
                db.execute(
                    "INSERT INTO wb_minutes_fact VALUES(?,?,?,?,?,?)",
                    (owner["project_id"], mid, "run1", "f-s1", 0, encode(facts[0])),
                )
            p_personal = svc._project_minutes(owner, mid, {"shared": False})
            p_shared = svc._project_minutes(owner, mid, {"shared": True})
            self.assertEqual("源一赵丁", p_personal["sections"]["actions"][0]["roles"].get("accepted"))
            self.assertNotIn("accepted", p_shared["sections"]["actions"][0]["roles"])

            # 3) Revoking Source 1 grant returns empty and MUST NOT fall through to Source 2
            self.assertEqual(
                200,
                c.post(route + "permissions", json={"expected_version": 1, "enabled": False}, headers=h_owner).status_code,
            )
            with wb.store.read_transaction() as db:
                m = wb.store._get(db, "wb_meeting", mid)
                res_revoked = apply_events(db, m, "run1", deepcopy(facts), owner["id"], wb=wb, include_local_speakers=True)
            self.assertIsNone(res_revoked[0]["source_refs"][0].get("confirmed_speaker"))
            self.assertNotIn("accepted", res_revoked[0]["roles"])

            # 4) Source 2 with missing/empty owner_id fails closed
            with wb.store.transaction() as db:
                db.execute("DELETE FROM records WHERE kind='wb_speaker_local_grant' AND id=?", (mid,))
                ms = wb.store._get(db, "wb_voice_local_meeting", mid)
                ms["owner_id"] = ""
                wb.store._put(db, "wb_voice_local_meeting", mid, ms)
                m = wb.store._get(db, "wb_meeting", mid)
                res_empty_owner = apply_events(db, m, "run1", deepcopy(facts), owner["id"], wb=wb, include_local_speakers=True)
            self.assertIsNone(res_empty_owner[0]["source_refs"][0].get("confirmed_speaker"))

    def test_p2_d08_multi_comma_hedge_question_named_negate_and_delegated_speech(self):
        # Multi-comma hedge, trailing question, named-subject post-negate -> all rejected
        for q in (
            "如果明天客户签字，下周一前，由王甲负责交付。",
            "由王甲负责接口，周五前提交，行吗？",
            "由王甲负责，但王甲还没同意。",
            "由王甲负责，不过这个还没定。",
        ):
            self.assertFalse(
                permitted_role("assigned", "王甲", [{"quote": q, "relation": "direct", "disputed": False}]),
                f"must reject: {q}",
            )
        # Explicit contrast reset after hedge still allowed
        self.assertTrue(
            permitted_role(
                "assigned",
                "李乙",
                [{"quote": "如果按老方案建议王甲负责，但最终由李乙负责交付。", "relation": "direct", "disputed": False}],
            )
        )

        # Delegated/reported speech must NEVER credit speaker as self-accepted
        from live.minutes_service import _self_acceptance_matches

        fact_base = {"fields": {"deliverable": "下午乙组会"}}
        for q in (
            "王甲让我来约下午乙组会。",
            "他说我来约下午乙组会。",
            "领导叫我来负责下午乙组会。",
        ):
            ref = {"confirmed_speaker": "张丙", "relation": "direct", "quote": q}
            self.assertFalse(_self_acceptance_matches(fact_base, ref), f"must reject delegated: {q}")
            connected = connect_actions(
                [
                    {
                        "id": "a1",
                        "kind": "action",
                        "fields": {"deliverable": "下午乙组会"},
                        "roles": {},
                        "field_sources": {},
                        "source_refs": [
                            {"segment_id": "s1", "revision": 1, "start": 0, "end": len(q), "relation": "direct", "quote": q}
                        ],
                    }
                ]
            )
            self.assertFalse(
                any(rc["role"] == "accepted" for rc in connected[0]["role_claims"]),
                f"connect_actions must not tag delegated quote as accepted: {q}",
            )

    def test_p2_d01_d06_d07_backup_root_epoch_eviction_and_read_header_8189_boundary(self):
        # D-01: macOS prod-shape backup root still resolves to ZSJH even if pwd lookup fails
        with tempfile.TemporaryDirectory(prefix="vera-r36-d01-") as td:
            prod_db = (
                Path(td).resolve()
                / "Library"
                / "Application Support"
                / "ZSJH"
                / "Workbench"
                / "workbench.sqlite3"
            )
            with patch("sys.platform", "darwin"), patch("pwd.getpwuid", side_effect=KeyError("missing")):
                self.assertEqual(prod_db.parent.parent, default_backup_root(prod_db))

        # D-07: VaultFS.read_header at exact 8189B boundary with truncated `---fake_key: 1` returns b""
        with tempfile.TemporaryDirectory(prefix="vera-r36-d07-") as td:
            vroot = Path(td).resolve()
            (vroot / ".obsidian").mkdir()
            prefix = b"---\nvera_id: abc\npad: "
            # Construct exact 8189 bytes before `---fake_key: 1\n` so readline(3) yields `b"---"`
            pad_len = 8189 - len(prefix) - 1  # -1 for trailing \n
            payload = prefix + (b"x" * pad_len) + b"\n---fake_key: 1\n---\nbody\n"
            assert len(payload[:8189]) == 8189
            (vroot / "edge.md").write_bytes(payload)
            st = os.stat(vroot)
            fs = VaultFS(str(vroot), [st.st_dev, st.st_ino])
            self.assertEqual(b"", fs.read_header("edge.md"))

        # D-06: disconnect -> reconnect same folder -> delete meeting bumps active GRANT.epoch
        with tempfile.TemporaryDirectory(prefix="vera-r36-d06-") as td:
            root = Path(td).resolve()
            app = create_app(
                root / "state" / "state.sqlite3",
                {
                    "TESTING": True,
                    "WORKBENCH_ROOT": root / "out",
                    "WORKBENCH_CAPABILITIES": {"minutes_v2": True},
                },
            )
            wb = app.extensions["workbench"]
            self.addCleanup(wb.store.close)
            wb.store.seed(fixture=True)
            owner = wb.store.authenticate("fixture-owner-0")
            mid = wb.create(owner, NewMeeting(title="内存索引驱逐测试", data_scope="synthetic"))["id"]
            wb.utterance(owner, mid, Utterance(text="合成发言。", segment_id="s1"))
            wb.control(owner, mid, "end")
            h = {"Authorization": "Bearer fixture-owner-0"}
            c = app.test_client()
            c.put(
                f"/live/v2/meetings/{mid}/personal-notes/n1",
                headers=h,
                json={"text": "特殊召回词条XYZ999", "expected_revision": 0},
            )
            vroot = root / "vault"
            (vroot / ".obsidian").mkdir(parents=True)
            (vroot / "Vera").mkdir()
            svc = wb.obsidian
            vid1 = svc.select(owner, str(vroot))["id"]
            ep1 = svc.list(owner)["vaults"][0]["epoch"]
            svc.configure(
                owner,
                vid1,
                {"expected_epoch": ep1, "enabled": True, "outputs": ["note"], "folder": "Vera", "ack_local_visibility": True},
            )
            prev_d06 = c.post(
                f"/live/v2/meetings/{mid}/exports",
                headers=h,
                json={"vault_id": vid1, "kinds": ["note"], "mode": "preview"},
            )
            self.assertEqual(200, prev_d06.status_code, prev_d06.data)
            self.assertEqual(
                200,
                c.post(
                    f"/live/v2/meetings/{mid}/exports",
                    headers=h,
                    json={
                        "vault_id": vid1,
                        "kinds": ["note"],
                        "mode": "publish",
                        "receipt": prev_d06.json["receipt"],
                    },
                ).status_code,
            )
            # Disconnect vault1, reconnect vault2 on same folder
            ep1_now = svc.list(owner)["vaults"][0]["epoch"]
            svc.configure(owner, vid1, {"expected_epoch": ep1_now}, disconnect=True)
            vid2 = svc.select(owner, str(vroot))["id"]
            ep2_before = svc.list(owner)["vaults"][0]["epoch"]
            # Delete meeting -> preserve() consumes NEG_ORIGIN and bumps active vault2 epoch immediately
            wb.delete_meeting(owner, mid, mid)
            ep2_after = svc.list(owner)["vaults"][0]["epoch"]
            self.assertGreater(ep2_after, ep2_before)


if __name__ == "__main__":
    unittest.main()
