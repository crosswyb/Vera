"""Only disposable, synthetic vaults. No Obsidian or production meetings are opened."""

import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from live.obsidian_files import VaultFS
from live.store import LiveError


class VaultFileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve() / "测试库"
        self.root.mkdir()
        (self.root / ".obsidian").mkdir()
        self.fs = VaultFS(self.root, VaultFS.identify(self.root))

    def test_safe_publish_excludes_existing_and_keeps_user_edits(self):
        with self.fs.folder("会议", create=True) as directory:
            self.fs.publish(directory, "例子.md", "one".encode(), ".vera-first.tmp")
            with self.assertRaises((FileExistsError, LiveError)):
                self.fs.publish(
                    directory, "例子.md", "two".encode(), ".vera-second.tmp"
                )
        self.assertEqual((self.root / "会议/例子.md").read_text(), "one")
        self.assertFalse(list((self.root / "会议").glob(".vera-*.tmp")))

    def test_operates_only_in_selected_ordinary_directories(self):
        (self.root / "别名").symlink_to(self.root.parent, target_is_directory=True)
        for folder in ("../越界", ".obsidian", "别名", "/tmp"):
            with self.subTest(folder=folder), self.assertRaises((OSError, LiveError)):
                with self.fs.folder(folder, create=True):
                    self.fail("unexpected folder")

    def test_identify_wraps_missing_obsidian_400_and_permission_denied_403(self):
        import os

        plain_dir = Path(self.temp.name).resolve() / "普通目录"
        plain_dir.mkdir()
        with self.assertRaises(LiveError) as missing_err:
            VaultFS.identify(plain_dir)
        self.assertEqual(missing_err.exception.status, 400)
        self.assertIn(".obsidian", str(missing_err.exception))

        file_marker_dir = Path(self.temp.name).resolve() / "伪造标记库"
        file_marker_dir.mkdir()
        (file_marker_dir / ".obsidian").write_text("not a directory")
        with self.assertRaises(LiveError) as not_dir_err:
            VaultFS.identify(file_marker_dir)
        self.assertEqual(not_dir_err.exception.status, 400)

        if os.geteuid() != 0:
            locked_root = Path(self.temp.name).resolve() / "无权限库"
            locked_root.mkdir(mode=0o700)
            (locked_root / ".obsidian").mkdir(mode=0o700)
            locked_root.chmod(0o000)
            self.addCleanup(lambda: locked_root.chmod(0o700))
            with self.assertRaises(LiveError) as root_perm_err:
                VaultFS.identify(locked_root)
            self.assertEqual(root_perm_err.exception.status, 403)
            locked_root.chmod(0o700)

            locked_marker = locked_root / ".obsidian"
            locked_marker.chmod(0o000)
            self.addCleanup(lambda: locked_marker.chmod(0o700))
            with self.assertRaises(LiveError) as marker_perm_err:
                VaultFS.identify(locked_root)
            self.assertEqual(marker_perm_err.exception.status, 403)
            locked_marker.chmod(0o700)

    def test_table_driven_markdown_escape_and_multiline_note_body(self):
        from live.obsidian_render import note_body, render, text

        readable = "请于 2026-12-26（周五）18:00 前完成：A/B 方案对比，达成 99.5% 目标！"
        self.assertEqual(text(readable), readable)

        hazards = (
            ("<img src=x onerror=1>", "&#60;img", "<img"),
            ("延迟 < 50ms 且覆盖率 > 80%", "&#60; 50ms 且覆盖率 &#62; 80%", "&lt;"),
            ("关联 [[内部页]] 与 ![[嵌入图]]", "&#91;&#91;内部页&#93;&#93;", "[[内部页]]"),
            ("- [ ] 伪造待办 ^blk", "&#45; &#91; &#93; 伪造待办 &#94;blk", "- [ ]"),
            ("#标签注入", "&#35;标签注入", "#标签"),
            ("~~~js", "&#126;&#126;&#126;js", "~~~"),
            ("金额 $100 至 $200", "&#36;100 至 &#36;200", "$100"),
            ("前缀 %%隐藏注释%% 后缀", "&#37;&#37;隐藏注释&#37;&#37;", "%%"),
            ("----", "&#45;---", None),
            ("- - -", "&#45; - -", None),
            ("1. 第一条", "&#49;. 第一条", None),
            ("12) 第十二条", "&#49;2) 第十二条", None),
        )
        for raw, expected_sub, forbidden in hazards:
            escaped = text(raw)
            with self.subTest(raw=raw):
                self.assertIn(expected_sub, escaped)
                if forbidden:
                    self.assertNotIn(forbidden, escaped)
        self.assertNotEqual(text("----"), "----")
        self.assertNotEqual(text("- - -"), "- - -")
        self.assertFalse(text("1. 第一条").startswith("1. "))

        multiline = "第一段：正常记录，标点清晰。\n\n- 第二段列表项\n----\n1. 第三段编号\n~~~"
        rendered_body = note_body(multiline)
        body_lines = rendered_body.splitlines()
        self.assertEqual(len(body_lines), 6)
        self.assertEqual(body_lines[0], "第一段：正常记录，标点清晰。")
        self.assertEqual(body_lines[1], "")
        self.assertTrue(body_lines[2].startswith("&#45; "))
        self.assertEqual(body_lines[3], "&#45;---")
        self.assertTrue(body_lines[4].startswith("&#49;. "))
        self.assertEqual(body_lines[5], "&#126;&#126;&#126;")

        vault_stub = {
            "id": "v1",
            "writer": "w1",
            "template": "project",
            "template_layout": {},
            "quotes": False,
        }
        md, _, _ = render(
            {"title": "多段手记会", "body": multiline, "offset_ms": 12000},
            mid="m1",
            vault=vault_stub,
            series="s1",
            rev=1,
            kind="note",
            source="local",
            path="Vera/note.md",
            clock="2026-12-26T00:00:00Z",
        )
        self.assertIn("第一段：正常记录，标点清晰。\n\n&#45; 第二段列表项\n&#45;---\n&#49;. 第三段编号\n&#126;&#126;&#126;", md)


import json
from flask import Flask, g

from live.obsidian_api import register_obsidian
from live.store import LiveStore
from live.workbench import Workbench


class SyntheticVaultServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        p = Path(self.temp.name).resolve()
        self.store = LiveStore(p / "state" / "test.sqlite")
        self.addCleanup(self.store.close)
        self.store.seed(fixture=True)
        self.owner = self.store.authenticate("fixture-owner-0")
        self.member = self.store.authenticate("fixture-member-1")
        self.wb = Workbench(self.store, p / "outputs")
        self.mid = "wb-example"
        with self.store.transaction() as db:
            self.store._put(
                db,
                "wb_meeting",
                self.mid,
                {
                    "id": self.mid,
                    "project_id": self.owner["project_id"],
                    "state": "ended",
                    "created_at": 1000,
                    "title": "季度试点",
                },
            )
        self.rev = 1
        self.title = "关于试点 <img src=https://invalid.invalid/a> 与 [[客户]]"
        self.tasks = [{"id": "T1", "text": "由乙召集试点复盘，请不晚于周五。"}]
        self.fact = {
            "id": "P1",
            "text": "试点须现场复现，限甲区。",
            "source_refs": [
                {"segment_id": "s-1", "revision": 1, "quote": "SENTINEL-Q"}
            ],
        }

        def projection(principal, mid):
            return {
                "title": self.title,
                "complete": True,
                "revision": self.rev,
                "sections": {
                    "actions": self.tasks,
                    "focus": [self.fact],
                    "personal": self.tasks,
                    "verification": [{"id": "q9", "text": "已查证：仍需现场验收。"}],
                },
            }

        self.app = Flask(__name__)
        self.app.config.update(
            TESTING=True, WORKBENCH_SPEECH_TOKEN="synthetic-test-token"
        )

        @self.app.before_request
        def owner():
            g.member = self.owner

        @self.app.errorhandler(LiveError)
        def error(exc):
            return {"error": str(exc)}, exc.status

        from live.minutes_restore import install
        from live.minutes_service import init

        install(self.app, self.wb, init)
        self.service = register_obsidian(self.app, self.wb, projection)
        self.addCleanup(self.service.close)
        self.client = self.app.test_client()
        self.vault = p / "例子库"
        self.vault.mkdir()
        (self.vault / ".obsidian").mkdir()
        self.vid = self.service.select(self.owner, str(self.vault))["id"]

    def configure(self, **fields):
        v = self.service.list(self.owner)["vaults"][0]
        return self.service.configure(
            self.owner, self.vid, {**fields, "expected_epoch": v["epoch"]}
        )

    def publish(self, mode="publish", kinds=None):
        return self.service.export(
            self.owner,
            self.mid,
            {
                "vault_id": self.vid,
                "mode": mode,
                "kinds": kinds or ["minutes", "personal"],
            },
        )["items"]

    def test_native_selection_requires_host_secret_and_owner(self):
        url = "/live/v2/vaults/native-select"
        self.assertEqual(
            self.client.post(url, json={"path": str(self.vault)}).status_code, 403
        )
        res = self.client.post(
            url,
            json={"path": str(self.vault)},
            headers={"X-ZSJH-Speech-Token": "synthetic-test-token"},
        )
        self.assertEqual(res.status_code, 200)
        self.assertNotIn(str(self.vault), str(res.json))
        with self.assertRaises(LiveError):
            self.service.list(self.member)
        self.assertEqual(len(list(self.vault.iterdir())), 1)

    def select_again(self, **fields):
        return self.client.post(
            "/live/v2/vaults/native-select",
            json={"path": str(self.vault), **fields},
            headers={"X-ZSJH-Speech-Token": "synthetic-test-token"},
        )

    def simulate_remount(self, *, legacy):
        from live.obsidian_vault import ART, GRANT, scoped

        with self.store.transaction() as db:
            grant = self.service.grant(db, self.owner, self.vid)
            grant["identity"][0] += 1
            if legacy:
                grant["identity"] = grant["identity"][:2]
            self.store._put(db, GRANT, self.vid, grant)
            for record in scoped(db, ART, self.owner, self.vid):
                record["file_id"][0] += 1
                self.store._put(db, ART, record["id"], record)

    def test_remount_preserves_legacy_receipts_after_native_confirmation(self):
        settings = self.configure(
            enabled=True, outputs=["minutes", "personal"], ack_local_visibility=True
        )
        written = self.publish()
        self.simulate_remount(legacy=True)
        with self.assertRaises(LiveError):
            self.publish("preview")
        response = self.select_again().json
        self.assertIn("reconnect", response)
        self.assertNotIn(str(self.vault), str(response))
        self.assertEqual(self.service.list(self.owner)["vaults"], [settings])
        self.assertEqual(self.select_again(reconnect="expired").status_code, 409)
        confirmed = self.select_again(reconnect=response["reconnect"]).json["vault"]
        self.assertEqual(confirmed, {**settings, "epoch": settings["epoch"] + 1})
        self.assertEqual(self.service.list(self.owner)["vaults"], [confirmed])
        self.assertEqual(self.select_again().json["vault"], confirmed)
        self.assertEqual(self.select_again(reconnect=response["reconnect"]).status_code, 409)
        preview = self.publish("preview")
        self.assertEqual([x["id"] for x in preview], [x["id"] for x in written])
        self.assertEqual([x["state"] for x in preview], ["unchanged"] * 2)
        self.assertFalse(any(x["edited"] for x in preview))

    def test_reconnect_rechecks_volume_and_rejects_replaced_root(self):
        with patch("live.obsidian_files.volume_uuid", return_value="a" * 32):
            self.vault = self.vault.parent / "另一库"
            self.vault.mkdir()
            (self.vault / ".obsidian").mkdir()
            self.vid = self.select_again().json["vault"]["id"]
            self.simulate_remount(legacy=False)
            token = self.select_again().json["reconnect"]
            with patch("live.obsidian_files.volume_uuid", return_value="b" * 32):
                self.assertEqual(self.select_again(reconnect=token).status_code, 409)
                self.assertEqual(self.select_again().status_code, 409)
            self.assertEqual(self.select_again(reconnect=token).json["vault"]["id"], self.vid)
            self.vault.rename(self.vault.parent / "原库")
            self.vault.mkdir()
            (self.vault / ".obsidian").mkdir()
            self.assertEqual(self.select_again().status_code, 409)
            self.assertEqual(len(self.service.list(self.owner)["vaults"]), 2)

    def test_legacy_reconnect_rolls_back_without_matching_export(self):
        from live.obsidian_vault import ART, GRANT, scoped

        self.configure(enabled=True, outputs=["minutes", "personal"], ack_local_visibility=True)
        written = self.publish()
        self.simulate_remount(legacy=True)
        with self.store.read_transaction(fenced=True) as db:
            before = [scoped(db, kind, self.owner) for kind in (GRANT, ART)]
        token = self.select_again().json["reconnect"]
        for item in written:
            (self.vault / item["path"]).write_text("unrelated note")
        self.assertEqual(self.select_again(reconnect=token).status_code, 409)
        with self.store.read_transaction(fenced=True) as db:
            self.assertEqual([scoped(db, kind, self.owner) for kind in (GRANT, ART)], before)

    def test_default_off_and_file_immutability_task_anchors_and_quotes(self):
        with self.assertRaises(LiveError):
            self.publish()
        self.configure(
            enabled=True,
            outputs=["personal", "minutes", "verification"],
            ack_local_visibility=True,
        )
        self.assertFalse(self.service.list(self.owner)["vaults"][0]["auto"])
        previews = self.publish("preview")
        self.assertNotIn("SENTINEL-Q", previews[0]["content"])
        self.assertNotIn("<img", previews[0]["content"])
        self.assertFalse((self.vault / "Vera").exists())
        written = self.publish()
        personal, minute = (self.vault / written[i]["path"] for i in (1, 0))
        self.assertEqual(minute.read_text().count("- [ ]"), 1)
        self.assertIn("由乙召集", personal.read_text())
        self.assertNotIn("- [ ]", personal.read_text())
        self.assertNotIn("与我相关", minute.read_text())
        old = minute.read_text().replace("- [ ]", "- [x]") + "\n我的注释"
        minute.write_text(old)
        self.assertEqual(
            [i["state"] for i in self.publish()], ["unchanged", "unchanged"]
        )
        self.tasks.append({"id": "T2", "text": "增加一项独立工作。"})
        self.rev += 1
        latest = self.publish()
        self.assertEqual(minute.read_text(), old)
        self.assertEqual([i["rev"] for i in latest], [2, 2])
        self.assertIn("有库内编辑", (self.vault / latest[0]["path"]).read_text())
        self.assertEqual((self.vault / latest[0]["path"]).read_text().count("- [ ]"), 1)
        self.assertNotIn("- [ ]", (self.vault / latest[1]["path"]).read_text())
        answer = self.publish(kinds=["verification"])
        self.assertEqual(len(answer), 1)
        self.assertNotIn("由乙召集", (self.vault / answer[0]["path"]).read_text())

    def test_history_exclusion_revoke_and_delete_never_touch_vault(self):
        self.configure(
            enabled=True, auto=True, outputs=["minutes"], ack_local_visibility=True
        )
        self.assertEqual(self.service.after_minutes(self.owner, self.mid), [])
        self.service.exclude(self.owner, self.mid, self.vid, True)
        with self.assertRaises(LiveError):
            self.publish(kinds=["minutes"])
        self.service.exclude(self.owner, self.mid, self.vid, False)
        rec = self.publish(kinds=["minutes"])[0]
        path = self.vault / rec["path"]
        old = path.read_bytes()
        with self.store.transaction() as db:
            self.service.forget_meeting(db, self.mid, self.owner["project_id"])
        self.assertEqual(path.read_bytes(), old)
        self.assertEqual(
            self.client.get("/live/v2/meetings/wb-example/exports").json["items"], []
        )
        self.service.configure(
            self.owner,
            self.vid,
            {"expected_epoch": self.service.list(self.owner)["vaults"][0]["epoch"]},
            disconnect=True,
        )
        self.assertEqual(self.service.list(self.owner)["vaults"], [])
        self.assertEqual(path.read_bytes(), old)

    def test_lookup_is_local_and_requires_separate_grants(self):
        d = self.vault / "允许"
        d.mkdir()
        f = d / "示范客户.md"
        f.write_text(
            '---\naliases: ["试点客户"]\n---\n\n请在甲区现场验收，周五前完成。'
        )
        b = self.vault / "其它"
        b.mkdir()
        (b / "s.md").write_text("甲区不应出现")
        self.configure(enabled=True, outputs=["minutes"], ack_local_visibility=True)
        url = "/live/v2/vaults/" + self.vid
        self.assertEqual(
            self.client.post(
                url + "/search",
                json={"query": "现场", "purpose": "ask", "explicit": True},
            ).status_code,
            403,
        )
        self.configure(match_folders=["允许"], read_folders=["允许"], purposes=["ask"])
        ent = self.client.post(url + "/entities", json={"query": "试点客户"}).json
        self.assertEqual(len(ent["candidates"]), 1)
        bind = self.client.post(
            "/live/v2/meetings/wb-example/vaults/" + self.vid + "/bindings",
            json={
                "query": "试点客户",
                "candidate": ent["candidates"][0]["candidate"],
                "expected_epoch": ent["epoch"],
            },
        )
        self.assertEqual(bind.status_code, 200, bind.json)
        got = self.client.post(
            url + "/search", json={"query": "甲区", "purpose": "ask", "explicit": True}
        ).json
        self.assertEqual([x["path"] for x in got["results"]], ["允许/示范客户.md"])
        self.assertFalse(got["cloud_used"])
        self.configure(read_folders=[], purposes=[])
        self.assertEqual(
            self.client.post(
                url + "/search",
                json={"query": "甲区", "purpose": "ask", "explicit": True},
            ).status_code,
            403,
        )
        self.assertEqual(
            f.read_text(),
            '---\naliases: ["试点客户"]\n---\n\n请在甲区现场验收，周五前完成。',
        )

    def test_verified_id_and_block_binding_rejects_unrelated_path(self):
        from urllib.parse import urlencode

        self.configure(enabled=True, outputs=["minutes"], ack_local_visibility=True)
        page = self.publish(kinds=["minutes"])[0]
        entry = self.client.get(
            "/live/v2/meetings/wb-example/exports/" + page["id"]
        ).json
        block = entry["blocks"][0]
        endpoint = "/live/v2/vaults/" + self.vid
        native = {"X-ZSJH-Speech-Token": "synthetic-test-token"}
        select = {"artifact_id": page["id"], "block_id": block}
        self.assertEqual(
            self.client.post(
                endpoint + "/open-target", json=select, headers=native
            ).status_code,
            409,
        )
        data = {
            "artifact_id": page["id"],
            "expected_epoch": 2,
            "confirmed_exact_page": True,
            "uri": "obsidian://open?"
            + urlencode({"vault": "0123456789abcdef", "file": "unrelated.md"}),
        }
        self.assertEqual(
            self.client.put(endpoint + "/verified-id", json=data).status_code, 409
        )
        data["uri"] = "obsidian://open?" + urlencode(
            {"vault": "0123456789abcdef", "file": page["path"]}
        )
        self.assertEqual(
            self.client.put(endpoint + "/verified-id", json=data).status_code, 200
        )
        response = self.client.post(
            endpoint + "/open-target", json=select, headers=native
        )
        self.assertEqual(response.status_code, 200, response.json)
        self.assertTrue(response.json["file"].endswith("#^" + block))

    def test_knowledge_requires_scope_and_evidence_get_is_readonly(self):
        self.fact.update(
            kind="principle",
            topic="何为通过",
            fields={"scope": "甲区试点", "condition": "现场可以复现"},
        )
        self.configure(enabled=True, outputs=["knowledge"], ack_local_visibility=True)
        route = "/live/v2/meetings/wb-example/vaults/" + self.vid + "/knowledge"
        before = sorted(self.vault.iterdir())
        opened = self.client.get(route)
        self.assertEqual(opened.status_code, 200, opened.json)
        self.assertEqual(sorted(self.vault.iterdir()), before)
        it = opened.json["items"][0]
        self.assertTrue(it["eligible"])
        self.assertEqual(it["reason"], "会上未说明。")
        res = self.client.post(
            route + "/" + it["id"],
            json={"action": "accept", "expected_revision": opened.json["revision"]},
        )
        self.assertEqual(res.status_code, 200, res.json)
        page = self.vault / res.json["artifact"]["path"]
        self.assertIn("现场可以复现", page.read_text())
        self.assertIn("会上未说明", page.read_text())
        self.assertIn("vera://open/", page.read_text())
        self.assertEqual(
            self.client.post(
                route + "/" + it["id"],
                json={"action": "accept", "expected_revision": 1},
            ).json["artifact"]["state"],
            "unchanged",
        )

    def test_saved_private_notes_do_not_require_model_and_are_independent(self):
        from live.minutes_service import init

        with self.store.transaction() as db:
            init(db)
            db.execute(
                "INSERT INTO wb_minutes_note VALUES(?,?,?,?,?,?)",
                (
                    self.owner["project_id"],
                    self.mid,
                    self.owner["id"],
                    "n1",
                    1,
                    json.dumps({"text": "本人私记不在纪要中", "offset_ms": 7000}),
                ),
            )
        self.configure(enabled=True, outputs=["note"], ack_local_visibility=True)

        def no_model(p, m):
            raise AssertionError("private notes should need no AI fact projection")

        self.service.minutes = no_model
        page = self.publish(kinds=["note"])[0]
        self.assertIn("本人私记不在纪要中", (self.vault / page["path"]).read_text())
        self.assertIn("7 秒", (self.vault / page["path"]).read_text())
        self.assertEqual(len(list(self.vault.rglob("*.md"))), 1)

    def test_real_utterance_reference_rejects_stale_source(self):
        from live.workbench_contracts import NewMeeting, Utterance
        import re

        real_mid = self.wb.create(
            self.owner, NewMeeting(title="合成投产会", data_scope="synthetic")
        )["id"]
        self.wb.utterance(
            self.owner,
            real_mid,
            Utterance(text="明确先验收再上线。", segment_id="seg-one"),
        )
        self.wb.control(self.owner, real_mid, "end")
        self.configure(enabled=True, outputs=["transcript"], ack_local_visibility=True)
        page = self.service.export(
            self.owner,
            real_mid,
            {"vault_id": self.vid, "mode": "publish", "kinds": ["transcript"]},
        )["items"][0]
        body = (self.vault / page["path"]).read_text()
        target = next(
            (
                m
                for m in re.findall(r"vera://open/([a-z0-9]+)/([a-z0-9]+)", body)
                if m[1] != "current"
            ),
            None,
        )
        self.assertIsNotNone(target, body)
        val = {"meeting": target[0], "anchor": target[1]}
        native = {"X-ZSJH-Speech-Token": "synthetic-test-token"}
        url = "/live/v2/vaults/resolve-link"
        out = self.client.post(url, json=val, headers=native)
        with self.store.read_transaction() as db:
            actual = self.store._all_by_meeting(db, "wb_segment", real_mid)[0]["id"]
        self.assertEqual(
            (out.status_code, out.json),
            (200, {"meeting_id": real_mid, "segment_id": actual, "revision": 1}),
        )
        with self.store.transaction() as db:
            key = real_mid + ":" + actual
            seg = self.store._get(db, "wb_segment", key)
            self.store._put(
                db, "wb_segment", key, {**seg, "revision": seg["revision"] + 1}
            )
        self.assertEqual(
            self.client.post(url, json=val, headers=native).status_code, 404
        )

    def test_crash_after_publish_before_receipt_recovers_only_original_file(self):
        from unittest.mock import patch

        self.configure(enabled=True, outputs=["minutes"], ack_local_visibility=True)
        original = self.store._put

        def lose_receipt(db, kind, key, value):
            if kind == "wb_obsidian_artifact" and value.get("state") == "written":
                raise RuntimeError("injected loss of receipt")
            original(db, kind, key, value)

        with (
            patch.object(self.store, "_put", side_effect=lose_receipt),
            self.assertRaisesRegex(RuntimeError, "receipt"),
        ):
            self.publish(kinds=["minutes"])
        pages = list(self.vault.rglob("*.md"))
        self.assertEqual(len(pages), 1)
        digest = pages[0].read_bytes()
        result = self.publish(kinds=["minutes"])
        self.assertEqual(result[0]["state"], "written")
        self.assertEqual(pages[0].read_bytes(), digest)
        self.assertEqual(list(self.vault.rglob("*.md")), pages)

    def test_user_file_collision_and_identical_replacement_not_trusted(self):
        self.configure(enabled=True, outputs=["minutes"], ack_local_visibility=True)
        p = self.vault / self.publish("preview", ["minutes"])[0]["path"]
        p.parent.mkdir()
        p.write_text("已经存在的手写资料")
        with self.assertRaises(LiveError):
            self.publish(kinds=["minutes"])
        self.assertEqual(p.read_text(), "已经存在的手写资料")
        with self.assertRaises(LiveError):
            self.publish(kinds=["minutes"])
        self.assertEqual(p.read_text(), "已经存在的手写资料")

    def test_index_without_cloud_single_char_staleness_and_fallback(self):
        from unittest.mock import patch
        import sqlite3

        notes = self.vault / "已授权"
        notes.mkdir()
        (notes / "客户.md").write_text("请在甲区现场完成验收。")
        self.configure(read_folders=["已授权"], purposes=["understand", "verify"])
        endpoint = "/live/v2/vaults/" + self.vid + "/search"
        args = {"query": "甲", "explicit": True, "purpose": "understand"}
        result = self.client.post(endpoint, json=args)
        self.assertEqual(result.json["results"][0]["text"], "请在甲区现场完成验收。")
        self.assertEqual(result.json["source"], "本机全文索引")
        (notes / "客户.md").write_text("已改为其他范围。")
        self.assertEqual(self.client.post(endpoint, json=args).json["results"], [])
        with patch.object(
            self.service.indexes,
            "get",
            side_effect=sqlite3.OperationalError("FTS disabled"),
        ):
            args["query"] = "范围"
            res = self.client.post(endpoint, json=args).json
            self.assertEqual(res["source"], "本机逐段检索")
            self.assertEqual(res["results"][0]["text"], "已改为其他范围。")
        self.configure(purposes=[])
        self.assertEqual(self.service.indexes.items, {})
        self.assertEqual(self.client.post(endpoint, json=args).status_code, 403)

    def test_inflight_search_cannot_restore_old_results_after_revocation(self):
        import sqlite3
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from live.obsidian_query import VaultQuery

        notes = self.vault / "已授权"
        notes.mkdir()
        body = "在甲区安装合成展板。"
        (notes / "展板.md").write_text(body)
        endpoint = "/live/v2/vaults/" + self.vid + "/search"
        args = {"query": "甲区", "explicit": True, "purpose": "understand"}
        pool = self.service.indexes
        get, decorate = pool.get, VaultQuery.decorate

        def search():
            return self.app.test_client().post(endpoint, json=args)

        for point in ("before_get", "after_page", "after_fallback", "regrant"):
            with self.subTest(point=point):
                self.configure(read_folders=["已授权"], purposes=["understand"])
                self.assertEqual(search().json["results"][0]["text"], body)
                waiting, resume = threading.Event(), threading.Event()

                def hold():
                    waiting.set()
                    self.assertTrue(resume.wait(5))

                def get_index(*a, **kw):
                    if threading.current_thread().name.startswith("vault-reader"):
                        if point == "before_get":
                            hold()
                        elif point == "after_fallback":
                            raise sqlite3.OperationalError("FTS disabled")
                    return get(*a, **kw)

                def finish_page(*a, **kw):
                    if point != "before_get" and threading.current_thread().name.startswith("vault-reader"):
                        hold()
                    return decorate(*a, **kw)

                with (
                    patch.object(pool, "get", get_index),
                    patch.object(VaultQuery, "decorate", finish_page),
                    ThreadPoolExecutor(max_workers=1, thread_name_prefix="vault-reader") as workers,
                ):
                    old = workers.submit(search)
                    try:
                        self.assertTrue(waiting.wait(5))
                        self.configure(purposes=[])
                        self.assertEqual(search().status_code, 403)
                        self.assertFalse(self.service.shares.hits)
                        if point == "regrant":
                            self.configure(purposes=["understand"])
                    finally:
                        resume.set()
                    response = old.result(timeout=5)
                self.assertIn(response.status_code, (403, 409))
                self.assertNotIn("results", response.json)
                self.assertNotIn(body, str(response.json))
                self.assertFalse(self.service.shares.hits)
                if point == "regrant":
                    self.assertEqual(search().json["results"][0]["text"], body)
                    self.service.shares.close()
                    self.assertEqual(search().status_code, 409)
                    self.assertFalse(self.service.shares.hits)
                else:
                    self.assertFalse(pool.items)

    def test_monitor_cannot_recreate_index_after_revocation(self):
        import threading

        (self.vault / "已授权").mkdir()
        pool = self.service.indexes
        get = pool.get
        ready, resume = threading.Event(), threading.Event()
        stale = []

        def get_index(*a, **kw):
            ready.set()
            if not resume.wait(5):
                raise AssertionError("monitor resume timed out")
            index = get(*a, **kw)
            stale.append(index)
            return index

        with patch.object(pool, "get", get_index):
            self.configure(read_folders=["已授权"], purposes=["understand"])
            try:
                self.assertTrue(ready.wait(5))
                worker = self.service.index_monitor.thread
                self.configure(purposes=[])
            finally:
                resume.set()
            worker.join(timeout=5)
            self.assertFalse(worker.is_alive())
        self.assertFalse(stale)
        self.assertFalse(pool.items)

    def test_http_preview_is_frozen_complete_or_explicitly_stale(self):
        self.configure(
            enabled=True, outputs=["minutes", "personal"], ack_local_visibility=True
        )
        url = "/live/v2/meetings/wb-example/exports"
        base = {"vault_id": self.vid, "kinds": ["personal", "minutes"]}
        self.assertEqual(
            self.client.post(url, json={**base, "mode": "publish"}).status_code, 409
        )
        signed = self.client.post(url, json={**base, "mode": "preview"}).json
        self.assertEqual([p["content"].count("- [ ]") for p in signed["items"]], [1, 0])
        self.fact["text"] = "甲区需三例全部通过。"
        self.rev += 1
        denied = self.client.post(
            url, json={**base, "mode": "publish", "receipt": signed["receipt"]}
        )
        self.assertEqual(denied.status_code, 409)
        self.assertEqual(len(list(self.vault.rglob("*.md"))), 0)
        preview = self.client.post(url, json={**base, "mode": "preview"}).json
        out = self.client.post(
            url, json={**base, "mode": "publish", "receipt": preview["receipt"]}
        )
        self.assertEqual(out.status_code, 200, out.json)
        self.assertTrue(out.json["complete"])
        for expect, got in zip(preview["items"], out.json["items"], strict=True):
            self.assertEqual((self.vault / got["path"]).read_text(), expect["content"])

    def test_question_recall_excludes_unrelated_lines_in_both_engines(self):
        from unittest.mock import patch
        import sqlite3

        d = self.vault / "资料"
        d.mkdir()
        (d / "设备采购.md").write_text(
            "到期必须归还试用设备；保管人负责交接。\n采购预算仅覆盖签约时的报价。"
        )
        (d / "维护.md").write_text("阀门检查的前提是工位断电和两人见证。")
        (d / "食堂.md").write_text("每日菜单在后厨黑板上公布。")
        self.configure(read_folders=["资料"], purposes=["ask", "verify"])
        u = "/live/v2/vaults/" + self.vid + "/search"
        from contextlib import nullcontext

        for method in (
            nullcontext(),
            patch.object(
                self.service.indexes, "get", side_effect=sqlite3.OperationalError()
            ),
        ):
            with method:
                for q, path in [
                    ("请问试用设备到期之后谁负责收回？", "设备采购.md"),
                    ("在检查阀门之前要先满足哪些条件呢？", "维护.md"),
                    ("量子纠缠", "#no"),
                ]:
                    out = self.client.post(
                        u, json={"query": q, "purpose": "ask", "explicit": True}
                    ).json["results"]
                    if path == "#no":
                        self.assertEqual(out, [])
                        continue
                    self.assertIn(path, out[0]["path"])
                    self.assertEqual(out[0]["kind"], "vault_passage")
                    self.assertEqual(out[0]["vault_lineage"]["epoch"], 2)
                    self.assertFalse(out[0]["independent_evidence"])

    def test_cloud_preview_is_one_shot_scoped_checked_after_queue_and_before_display(
        self,
    ):
        from threading import RLock, Event
        from types import SimpleNamespace
        from unittest.mock import patch
        from contextlib import contextmanager
        from live.meeting_ask import MeetingAsk
        from live.provider_settings import Services, ModelService, SearchService
        from live.workbench_runtime import TextModel
        from live.model_budget import ModelBudget
        import io

        cfg = ModelService(
            provider="openai_compatible",
            base_url="https://synthetic.invalid/team/a",
            name="testmodel",
            api_key="synthetic-only",
        )
        w = self.wb
        w.provider_settings = SimpleNamespace(
            current=Services(model=cfg, search=SearchService()),
            lock=RLock(),
            search_epoch=None,
        )
        w.meeting_ask = MeetingAsk(w, w.provider_settings)
        w.meeting_ask.sync_recipient()
        recipient = w.meeting_ask.current_recipient()["recipient_id"]
        w.capabilities["model_enabled"] = True
        with self.store.transaction() as db:
            old = w._meeting(db, self.owner, self.mid)
            old.update(
                data_scope="real",
                permissions={
                    "model": True,
                    "model_recipient": recipient,
                    "updated_at": 4,
                },
            )
            self.store._put(db, "wb_meeting", self.mid, old)
        c = TextModel(
            ModelBudget(path=str(self.vault.parent / "model-budget.sqlite"), limit=8),
            cfg,
        )
        self.addCleanup(c.close)
        w.runtime = SimpleNamespace(model=c, stop_event=Event())
        self.configure(read_folders=[], purposes=["ask"])
        d = self.vault / "读"
        d.mkdir()
        pp = d / "part.md"
        pp.write_text("隐去未选中的另一行\n已选笔记片段")
        self.configure(read_folders=["读"])
        u = "/live/v2/meetings/" + self.mid + "/vaults/" + self.vid

        def prep():
            hits = self.client.post(
                "/live/v2/vaults/" + self.vid + "/search",
                json={"explicit": True, "query": "已选", "purpose": "ask"},
            ).json["results"]
            h = hits[0]
            data = {
                "purpose": "ask",
                "question": "说明这段约束。",
                "selection": [
                    {
                        "path": h["path"],
                        "line": h["line"],
                        "block_id": h["vault_lineage"]["block_id"],
                    }
                ],
            }
            a = self.client.post(u + "/model-preview", json=data)
            self.assertEqual(a.status_code, 200, a.json)
            self.assertEqual(a.json["selected"][0]["text"], "已选笔记片段")
            self.assertEqual(
                a.json["recipient"]["endpoint"],
                "https://synthetic.invalid/team/a/chat/completions",
            )
            return a.json["ticket"]

        def send(t):
            return self.client.post(
                u + "/model-send", json={"ticket": t, "consent": True}
            )

        calls = []
        on_response = [None]
        response_status = [200]

        class Conn:
            sock = None

            def __init__(s, host, port, timeout):
                self.assertEqual(host, "synthetic.invalid")

            def connect(s):
                pass

            def close(s):
                pass

            def request(s, method, url, body, headers):
                self.assertEqual(method, "POST")
                self.assertEqual(url, "/team/a/chat/completions")
                body = json.loads(body)
                self.assertNotIn("隐去未选中的另一行", str(body))
                self.assertNotIn("part.md", str(body))
                self.assertFalse("tools" in body)
                self.assertEqual(
                    json.loads(body["messages"][1]["content"])["passages"],
                    ["已选笔记片段"],
                )
                calls.append(url)

            def getresponse(s):
                if on_response[0]:
                    on_response[0]()
                response = io.BytesIO(
                    json.dumps(
                        {"choices": [{"message": {"content": '{"text":"合成返回"}'}}]}
                    ).encode()
                )
                response.status = response_status[0]
                return response

        with patch("live.obsidian_share.http.client.HTTPSConnection", Conn):
            one = prep()
            ok = send(one)
            self.assertEqual(ok.status_code, 200, ok.json)
            self.assertEqual(ok.json["kind"], "vault_derived")
            self.assertNotEqual(send(one).status_code, 200)
            t = prep()
            pp.write_text("隐去未选中的另一行\n修改后的内容")
            self.assertEqual(send(t).status_code, 409)
            self.assertEqual(len(calls), 1)
            pp.write_text("隐去未选中的另一行\n已选笔记片段")
            t = prep()
            w.provider_settings.current = Services(
                search=SearchService(),
                model=cfg.model_copy(
                    update={"base_url": "https://synthetic.invalid/team/b"}
                ),
            )
            self.assertEqual(send(t).status_code, 409)
            self.assertEqual(len(calls), 1)
            w.provider_settings.current = Services(model=cfg, search=SearchService())
            t = prep()

            @contextmanager
            def revoke_in_slot():
                self.configure(purposes=[])
                yield

            with patch("live.workbench_runtime.MODEL_SLOTS", revoke_in_slot()):
                self.assertIn(send(t).status_code, (403, 409))
            self.assertEqual(len(calls), 1)
            self.configure(purposes=["ask"])
            # The dedicated transport is single-hop, so a redirect does not issue a second request.
            redirect = prep()
            response_status[0] = 302
            returned = send(redirect)
            self.assertEqual(returned.status_code, 502)
            self.assertEqual(len(calls), 2)
            response_status[0] = 200
            t = prep()
            on_response[0] = lambda: self.configure(purposes=[])
            denied = send(t)
            self.assertIn(denied.status_code, (403, 409))
            self.assertNotIn("合成返回", str(denied.json))
            self.assertEqual(len(calls), 3)
            with self.store.read_transaction() as db:
                self.assertFalse(
                    db.execute(
                        "SELECT 1 FROM records WHERE data LIKE '%合成返回%'"
                    ).fetchone()
                )

    def test_named_template_copy_data_only_reusable_and_preserves_old_page(self):
        g = self.configure(
            enabled=True,
            outputs=["minutes"],
            ack_local_visibility=True,
            template_layout={
                "title_prefix": "试点",
                "name": "甲",
                "date_style": "cn",
                "tags": ["客户/甲"],
                "properties": {"阶段": "评估中"},
                "tasks": "plain",
            },
        )
        url = "/live/v2/vaults/" + self.vid + "/templates"
        copied = self.client.post(
            url, json={"expected_epoch": g["epoch"], "name": "试点本地模板"}
        ).json
        result = self.publish(kinds=["minutes"])[0]
        content = (self.vault / result["path"]).read_text()
        self.assertIn("1970年", result["path"])
        self.assertIn("客户/甲", content)
        self.assertIn('"阶段": "评估中"', content)
        self.assertNotIn("- [ ] ", content)
        bad = self.client.put(
            "/live/v2/vaults/" + self.vid,
            json={
                "expected_epoch": copied["vault"]["epoch"],
                "template_layout": {"properties": {"vera_id": "ignored"}},
            },
        )
        self.assertEqual(bad.status_code, 400)
        changed = self.configure(
            template_layout={"date_style": "none", "title_prefix": "新"}
        )
        self.assertNotIn("1970年", self.publish(kinds=["minutes"])[0]["path"])
        restored = self.client.put(
            url + "/" + copied["template_id"], json={"expected_epoch": changed["epoch"]}
        ).json
        self.assertEqual(restored["vault"]["template_layout"]["tasks"], "plain")
        self.assertEqual((self.vault / result["path"]).read_text(), content)

    def test_sealed_audio_is_independently_opted_in_byte_exact_and_no_transcript_dependency(
        self,
    ):
        import wave
        from live.recording_archive import identity

        root = self.vault.parent / "outputs"
        recordings = root / "synthetic-audio"
        recordings.mkdir()
        files = []
        for channel in ("system", "microphone"):
            source = recordings / (channel + ".wav")
            with wave.open(str(source), "wb") as f:
                f.setparams((1, 2, 8000, 400, "NONE", "not compressed"))
                f.writeframes(b"\x01\x00" * 400)
            files.append(
                {
                    "source": channel,
                    "id": "synthetic-" + channel,
                    "state": "saved",
                    "duration_ms": 50,
                    "path": "synthetic-audio/" + source.name,
                    "identity": identity(source),
                }
            )
        with self.store.transaction() as db:
            m = self.wb._meeting(db, self.owner, self.mid)
            m.update(
                output_root=str(root), directory="synthetic-audio", recordings=files
            )
            self.store._put(db, "wb_meeting", self.mid, m)
        self.assertEqual(list(self.vault.glob("**/*.wav")), [])
        self.configure(enabled=True, outputs=["minutes"], ack_local_visibility=True)
        with self.assertRaises(LiveError):
            self.publish(kinds=["audio"])
        self.configure(outputs=["audio"], ack_local_visibility=True)
        call = lambda mode, **kw: self.client.post(
            "/live/v2/meetings/" + self.mid + "/exports",
            json={"vault_id": self.vid, "kinds": ["audio"], "mode": mode, **kw},
        )
        preview = call("preview")
        self.assertEqual(preview.status_code, 200, preview.json)
        self.assertEqual(len(preview.json["items"]), 2)
        self.assertTrue(all(i["duration_ms"] == 50 for i in preview.json["items"]))
        self.assertFalse((self.vault / "Vera").exists())
        written = call("publish", receipt=preview.json["receipt"])
        self.assertEqual(written.status_code, 200, written.json)
        self.assertTrue(written.json["complete"], written.json)
        for item, initial in zip(written.json["items"], files):
            dest = self.vault / item["path"]
            self.assertEqual(dest.read_bytes(), (root / initial["path"]).read_bytes())
            with wave.open(str(dest), "rb") as w:
                self.assertEqual(w.getnframes(), 400)
        self.assertFalse(list(self.vault.rglob("*.md")))
        pre = call("preview")
        self.assertEqual([i["state"] for i in pre.json["items"]], ["unchanged"] * 2)
        (root / files[0]["path"]).write_bytes(b"not a recording")
        damaged = call("preview")
        self.assertEqual(damaged.status_code, 200)
        self.assertFalse(damaged.json["complete"])
        self.assertEqual(
            [i["state"] for i in damaged.json["items"]], ["blocked", "unchanged"]
        )

    def test_pre_move_crash_recovers_only_known_private_stage_after_restart(self):
        from unittest.mock import patch
        from live.obsidian_vault import VaultService

        self.configure(enabled=True, outputs=["minutes"], ack_local_visibility=True)
        for _ in range(3):
            with patch(
                "live.obsidian_vault.exclusive_move",
                side_effect=OSError("synthetic loss of process before rename"),
            ):
                with self.assertRaises(OSError):
                    self.publish(kinds=["minutes"])
            self.service = VaultService(self.wb, self.service.minutes)
            result = self.publish(kinds=["minutes"])
            self.assertEqual(result[0]["state"], "written")
            self.assertTrue((self.vault / result[0]["path"]).exists())
            self.rev += 1
            self.tasks.append(
                {"id": "T" + str(self.rev), "text": "合成新事项 " + str(self.rev)}
            )
        self.assertEqual(len(list(self.vault.rglob("*.md"))), 3)

    def test_manual_publish_rejects_unpreviewed_note_added_between_check_and_write(self):
        from unittest.mock import patch
        from live.minutes_service import init

        def insert_note(nid, text, offset_ms=1000):
            with self.store.transaction() as db:
                init(db)
                db.execute(
                    "INSERT INTO wb_minutes_note VALUES(?,?,?,?,?,?)",
                    (
                        self.owner["project_id"],
                        self.mid,
                        self.owner["id"],
                        nid,
                        1,
                        json.dumps({"text": text, "offset_ms": offset_ms}),
                    ),
                )

        self.configure(enabled=True, outputs=["note"], ack_local_visibility=True)
        insert_note("n1", "合成手记 A", 1000)
        preview = self.client.post(
            "/live/v2/meetings/" + self.mid + "/exports",
            json={"vault_id": self.vid, "kinds": ["note"], "mode": "preview"},
        )
        self.assertEqual(preview.status_code, 200, preview.json)
        receipt = preview.json["receipt"]

        # Simulate another tab saving private note B right after preview re-check and before export publish!
        n2_id = None
        orig_special = self.service._special
        call_count = {"n": 0}

        def racy_special(p, mid, kind, item=None):
            if kind == "note" and item is None:
                call_count["n"] += 1
                if call_count["n"] == 2:
                    nonlocal n2_id
                    n2_id = "n2"
                    insert_note(n2_id, "未预览私人手记 B", 2000)
            return orig_special(p, mid, kind, item)

        written_items = []
        orig_export_one = self.service._export_one

        def spy_export_one(*args, **kwargs):
            if args[6] == "publish":
                written_items.append(args[5])
            return orig_export_one(*args, **kwargs)

        with patch.object(self.service, "_special", side_effect=racy_special), patch.object(
            self.service, "_export_one", side_effect=spy_export_one
        ):
            pub = self.client.post(
                "/live/v2/meetings/" + self.mid + "/exports",
                json={"vault_id": self.vid, "kinds": ["note"], "mode": "publish", "receipt": receipt},
            )
        self.assertEqual(pub.status_code, 409, pub.json)
        self.assertIsNotNone(n2_id)
        self.assertNotIn(n2_id, written_items)
        self.assertEqual(written_items, [])
        self.assertEqual(list(self.vault.rglob("*.md")), [])

    def test_audio_folder_change_allocates_new_rev_and_preserves_old_folder_file(self):
        import wave
        from live.recording_archive import identity

        root = self.vault.parent / "outputs"
        meeting_dir = root / "synthetic-audio-move"
        meeting_dir.mkdir(parents=True, exist_ok=True)
        wav_path = meeting_dir / "01-原始音频-microphone-e1.wav"
        with wave.open(str(wav_path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(8000)
            w.writeframes(b"\x01\x02" * 400)
        rec = {
            "id": "e1:microphone",
            "epoch": "e1",
            "source": "microphone",
            "state": "saved",
            "path": str(wav_path.relative_to(root)),
            "identity": identity(wav_path),
            "duration_ms": 50,
            "bytes": wav_path.stat().st_size,
        }
        with self.store.transaction() as db:
            m = self.wb._meeting(db, self.owner, self.mid)
            m.update(output_root=str(root), directory="synthetic-audio-move", recordings=[rec])
            self.store._put(db, "wb_meeting", self.mid, m)

        self.configure(enabled=True, outputs=["audio"], folders={"audio": "AudioA"}, ack_local_visibility=True)
        p1 = self.client.post(
            "/live/v2/meetings/" + self.mid + "/exports",
            json={"vault_id": self.vid, "kinds": ["audio"], "mode": "preview"},
        )
        w1 = self.client.post(
            "/live/v2/meetings/" + self.mid + "/exports",
            json={"vault_id": self.vid, "kinds": ["audio"], "mode": "publish", "receipt": p1.json["receipt"]},
        )
        self.assertEqual(w1.status_code, 200, w1.json)
        path1 = w1.json["items"][0]["path"]
        self.assertTrue(path1.startswith("AudioA/"))
        self.assertTrue((self.vault / path1).is_file())

        # Change audio output folder to AudioB -> must allocate r2 in AudioB and keep AudioA/r1 untouched
        self.configure(folders={"audio": "AudioB"}, ack_local_visibility=True)
        p2 = self.client.post(
            "/live/v2/meetings/" + self.mid + "/exports",
            json={"vault_id": self.vid, "kinds": ["audio"], "mode": "preview"},
        )
        self.assertEqual(p2.status_code, 200, p2.json)
        self.assertEqual(p2.json["items"][0]["rev"], 2)
        w2 = self.client.post(
            "/live/v2/meetings/" + self.mid + "/exports",
            json={"vault_id": self.vid, "kinds": ["audio"], "mode": "publish", "receipt": p2.json["receipt"]},
        )
        self.assertEqual(w2.status_code, 200, w2.json)
        self.assertTrue(w2.json["complete"])
        path2 = w2.json["items"][0]["path"]
        self.assertTrue(path2.startswith("AudioB/"))
        self.assertTrue((self.vault / path1).is_file())
        self.assertTrue((self.vault / path2).is_file())

    def test_preview_and_publish_expose_edited_and_source_revision_after_manual_edit(self):
        self.configure(enabled=True, outputs=["minutes"], ack_local_visibility=True)
        url = "/live/v2/meetings/" + self.mid + "/exports"
        base = {"vault_id": self.vid, "kinds": ["minutes"]}

        p1 = self.client.post(url, json={**base, "mode": "preview"})
        self.assertEqual(p1.status_code, 200, p1.json)
        self.assertEqual(p1.json["items"][0]["state"], "preview")
        self.assertIsNone(p1.json["items"][0]["previous_path"])
        self.assertIs(p1.json["items"][0]["edited"], False)
        self.assertEqual(p1.json["items"][0]["source_revision"], self.rev)

        w1 = self.client.post(
            url, json={**base, "mode": "publish", "receipt": p1.json["receipt"]}
        )
        self.assertEqual(w1.status_code, 200, w1.json)
        item1 = w1.json["items"][0]
        self.assertEqual(item1["state"], "written")
        self.assertIs(item1["edited"], False)
        self.assertEqual(item1["source_revision"], self.rev)

        # User edits r1.md in Obsidian, then revises minutes in Vera -> preview & written MUST report edited=True and new source_revision.
        note_path = self.vault / item1["path"]
        original_edited = note_path.read_text() + "\n用户库内手写备注。\n"
        note_path.write_text(original_edited)
        self.fact["text"] = "试点须双人现场复现，限甲区。"
        self.rev += 1

        p2 = self.client.post(url, json={**base, "mode": "preview"})
        self.assertEqual(p2.status_code, 200, p2.json)
        p2_item = p2.json["items"][0]
        self.assertEqual(p2_item["state"], "preview")
        self.assertIs(p2_item["edited"], True)
        self.assertEqual(p2_item["previous_path"], item1["path"])
        self.assertNotEqual(p2_item["path"], item1["path"])
        self.assertEqual(p2_item["source_revision"], self.rev)

        w2 = self.client.post(
            url, json={**base, "mode": "publish", "receipt": p2.json["receipt"]}
        )
        self.assertEqual(w2.status_code, 200, w2.json)
        w2_item = w2.json["items"][0]
        self.assertEqual(w2_item["state"], "written")
        self.assertIs(w2_item["edited"], True)
        self.assertEqual(w2_item["source_revision"], self.rev)
        self.assertEqual(note_path.read_text(), original_edited)

        # Re-previewing without further changes returns unchanged with source_revision preserved.
        p3 = self.client.post(url, json={**base, "mode": "preview"})
        self.assertEqual(p3.status_code, 200, p3.json)
        self.assertEqual(p3.json["items"][0]["state"], "unchanged")
        self.assertIs(p3.json["items"][0]["edited"], False)
        self.assertEqual(p3.json["items"][0]["source_revision"], self.rev)
