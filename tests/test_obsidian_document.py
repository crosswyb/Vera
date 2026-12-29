"""Single-owner minutes publication, using only synthetic meetings and disposable vaults."""

import errno
import json
import os
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlencode

from live import obsidian_retry
from live.store import LiveError
from live.minutes_pipeline import ScanPage, generate
from live.obsidian_files import VaultFS, fingerprint
from live.obsidian_render import opaque, render
from live.obsidian_vault import ART, GRANT, PREVIEW, scoped
from live.store import LiveError
from live.workbench_contracts import NewMeeting, Utterance
from tests import test_minutes_obsidian_release_1226 as fixture


class DocumentPublicationTests(TestCase):
    setUp = fixture.MinutesObsidianSpecs1226Tests.setUp
    _configure_vault = fixture.MinutesObsidianSpecs1226Tests._configure_vault

    def meeting(self, text="## 结论\n- 周五提交报告。"):
        self.mid = self.wb.create(
            self.owner, NewMeeting(title="合成周会", data_scope="synthetic")
        )["id"]
        self.wb.utterance(self.owner, self.mid, Utterance(text="周五提交报告。", segment_id="s1"))
        self.wb.control(self.owner, self.mid, "end")
        self.base = "/live/v2/meetings/" + self.mid
        self.svc = self.wb.obsidian
        work = self.wb.summary_work(self.agent)
        if text is None:
            self.review_friday(work)
        else:
            self.wb.finish_summary(self.agent, work, {"draft": text})

    def status(self):
        out = self.client.get(self.base + "/exports", headers=self.h)
        self.assertEqual(200, out.status_code, out.json)
        return out.json

    def write(self, rev, receipt=None, kinds=None, status=200):
        body = {"vault_id": self.vid, "kinds": kinds or ["minutes"], "mode": "preview"}
        if rev is not None:
            body["draft_revision"] = rev
        if receipt:
            body.update(receipt=receipt, mode="publish")
        out = self.client.post(self.base + "/exports", headers=self.h, json=body)
        self.assertEqual(status, out.status_code, out.json)
        return out.json

    def edit(self, text="下周一提交报告。", revision=1):
        out = self.client.put(
            self.base + "/minutes/draft", headers=self.h,
            json={"revision": revision, "markdown": text},
        )
        self.assertEqual(200, out.status_code, out.json)

    def review_friday(self, work=None):
        if work is None:
            self.wb.retry_summary(self.owner, self.mid, regenerate=True, v2=True)
            work = self.wb.summary_work(self.agent)

        def model(system, data, contract, validate, **kw):
            ref = {"span": 1, "quote": "周五提交报告。"}
            if contract is ScanPage:
                return validate(contract.model_validate({"coverage": [1], "claims": [{
                    "kind": "action", "text": "周五提交报告", "state": "assigned",
                    "topic": "报告", "refs": [ref],
                    "fields": [{"field": "due", "value": "周五", "refs": [ref]}],
                }]}))
            return validate(contract.model_validate({"verdicts": [{
                "candidate": 1, "disposition": "retain", "supported_text": "周五提交报告",
                "supported_fields": ["due"], "verified_state": "assigned",
                "evidence": [ref], "emphasis": True,
            }]}))

        self.wb.finish_summary(self.agent, work, generate(model, work))

    def legacy_review_then_body(self):
        self.meeting(None)
        first = self.write(None, self.write(None)["receipt"])["items"][0]
        self.wb.retry_summary(self.owner, self.mid, regenerate=True, v2=True, draft_only=True)
        self.wb.finish_summary(self.agent, self.wb.summary_work(self.agent), {"draft": "正文初稿。"})
        self.edit()
        return first

    def test_single_historical_review_series_continues_when_owner_adopts_document(self):
        self._configure_vault(enabled=True, outputs=["minutes"], ack_local_visibility=True)
        first = self.legacy_review_then_body()
        prior = (self.vault / first["path"]).read_bytes()
        second = self.write(2, self.write(2)["receipt"])["items"][0]
        self.assertEqual(2, second["rev"])
        self.assertEqual(prior, (self.vault / first["path"]).read_bytes())
        self.assertIn("下周一", (self.vault / second["path"]).read_text())

    def test_two_historical_r1_receipts_continue_only_owner_series_and_check_both_intents(self):
        self._configure_vault(enabled=True, outputs=["minutes"], ack_local_visibility=True)
        first = self.legacy_review_then_body()
        # Recreate the second, independent r1 receipt shape persisted by build 91.
        with self.wb.store.transaction() as db:
            v = self.svc.grant(db, self.owner, self.vid)
            old = self.wb.store._get(db, ART, first["id"])
            series = opaque(self.vid, self.mid, "minutes", "draft")
            path = "Vera/合成正文 r1.md"
            doc = self.svc._current(self.owner, self.mid, "minutes", "draft", v)
            raw, _, _ = render(doc, mid=self.mid, vault=v, series=series, rev=1, kind="minutes",
                               source=2, path=path, clock=old["clock"])
            file = self.vault / path
            file.write_text(raw)
            semantic = fingerprint(json.dumps([
                doc["title"], [doc["draft"], 2], "minutes", [], False, "project", [], {}, "Vera",
            ], ensure_ascii=False, sort_keys=True).encode())
            record = {**old, "id": opaque(series, 1), "series": series, "source_revision": 2,
                      "draft": True, "path": path, "semantic": semantic, "hash": fingerprint(raw.encode()),
                      "file_id": [file.stat().st_dev, file.stat().st_ino], "anchors": {}, "sources": {}}
            self.wb.store._put(db, ART, record["id"], record)
        self.assertEqual(record["id"], self.status()["documents"][0]["id"])
        self.assertEqual("unchanged", self.write(2)["items"][0]["state"])
        self.wb.retry_summary(self.owner, self.mid, regenerate=True, v2=True, draft_only=True)
        self.wb.finish_summary(self.agent, self.wb.summary_work(self.agent), {"draft": "未采用的建议。"})
        self.assertEqual("current", self.status()["documents"][0]["state"])
        self.edit("改为周二。", revision=3)
        second = self.write(4, self.write(4)["receipt"])["items"][0]
        self.assertEqual(opaque(series, 2), second["id"])
        self.assertEqual(raw, file.read_text())
        self.assertIn("周五", (self.vault / first["path"]).read_text())
        with self.wb.store.transaction() as db:
            pending = {**old, "id": opaque(old["series"], 2), "rev": 2,
                       "state": "intent", "phase": "publishing"}
            self.wb.store._put(db, ART, pending["id"], pending)
        self.assertEqual("pending", self.status()["documents"][0]["state"])
        self.write(4, status=409)
        self.assertEqual(3, len(list(self.vault.rglob("*.md"))))

    def test_new_transcript_scope_never_expands_automatic_legacy_review_grant(self):
        self._configure_vault(enabled=True, auto=True, outputs=["minutes"], ack_local_visibility=True)
        self._configure_vault(document_transcript=True, outputs=["minutes", "transcript"],
                              ack_local_visibility=True)
        self.meeting(None)
        self.svc.after_minutes(self.owner, self.mid)
        self.assertEqual(["minutes"], [r["kind"] for r in self.status()["items"]])
        self.meeting()
        self.svc.after_document(self.owner, self.mid)
        self.assertFalse(self.status()["items"])

    def test_adding_transcript_does_not_cancel_existing_body_consent_or_backfill(self):
        self._configure_vault(enabled=True, document_auto=True, outputs=["minutes"], ack_local_visibility=True)
        self.meeting()
        self._configure_vault(document_transcript=True, outputs=["minutes", "transcript"],
                              folders={"transcript": "原话"}, ack_local_visibility=True)
        self.svc.after_document(self.owner, self.mid)
        self.assertEqual(["minutes"], [r["kind"] for r in self.status()["items"]])
        self.assertEqual("not_saved", self.status()["documents"][0]["transcript_state"])
        self.meeting()
        self._configure_vault(folders={"transcript": "新原话"}, ack_local_visibility=True)
        self.svc.after_document(self.owner, self.mid)
        self.assertEqual(["minutes"], [r["kind"] for r in self.status()["items"]])
        self.meeting()
        self._configure_vault(folders={"minutes": "新纪要", "transcript": "新原话"}, ack_local_visibility=True)
        self.svc.after_document(self.owner, self.mid)
        self.assertFalse(self.status()["items"])

    def test_independent_legacy_transcript_survives_document_opt_in_and_out(self):
        outputs = ["minutes", "transcript"]
        grant = self._configure_vault(enabled=True, auto=True, outputs=outputs, ack_local_visibility=True)
        with self.wb.store.transaction() as db:
            old = self.wb.store._get(db, GRANT, self.vid)
            for key in ("independent_transcript", "document_transcript", "document_auto", "auto_outputs"):
                old.pop(key, None)
            self.wb.store._put(db, GRANT, self.vid, old)
        self.assertTrue(self.wb.obsidian.list(self.owner)["vaults"][0]["independent_transcript"])
        self.meeting(None)
        self.svc.after_minutes(self.owner, self.mid)
        old_paths = {r["path"] for r in self.status()["items"]}
        self.assertEqual(2, len(old_paths))
        for enabled in (True, False):
            grant = self._configure_vault(document_transcript=enabled, outputs=outputs, ack_local_visibility=True)
            self.assertTrue(grant["independent_transcript"])
            self.assertIn("transcript", grant["outputs"])
            self.assertEqual(old_paths, {r["path"] for r in self.status()["items"]})
        self.write(None, kinds=["transcript"])
        self.meeting(None)
        self.svc.after_minutes(self.owner, self.mid)
        self.assertEqual(["minutes", "transcript"], sorted(r["kind"] for r in self.status()["items"]))
        revoked = self._configure_vault(outputs=["minutes"], ack_local_visibility=True)
        self.assertFalse(revoked["independent_transcript"])
        self.assertEqual(["minutes"], [r["kind"] for r in self.status()["items"]])

    def test_attachment_only_is_not_an_independent_grant_and_removes_output_on_revoke(self):
        self._configure_vault(enabled=True, auto=True, outputs=["minutes"], ack_local_visibility=True)
        outputs = ["minutes", "transcript"]
        grant = self._configure_vault(outputs=outputs, document_transcript=True, ack_local_visibility=True)
        self.assertFalse(grant["independent_transcript"])
        self.meeting()
        self.write(None, kinds=["transcript"], status=403)
        self.write(1, self.write(1, kinds=outputs)["receipt"], kinds=outputs)
        grant = self._configure_vault(document_transcript=False, outputs=outputs, ack_local_visibility=True)
        self.assertFalse(grant["independent_transcript"])
        self.assertNotIn("transcript", grant["outputs"])
        self.assertEqual(["minutes"], [r["kind"] for r in self.status()["items"]])
        self.meeting(None)
        self.svc.after_minutes(self.owner, self.mid)
        self.assertEqual(["minutes"], [r["kind"] for r in self.status()["items"]])
        self.assertEqual(3, len(list(self.vault.rglob("*.md"))))

    def test_private_attachment_can_be_reused_after_explicit_switch_to_manual_only(self):
        outputs = ["minutes", "transcript"]
        self._configure_vault(enabled=True, outputs=outputs, document_transcript=True,
                              ack_local_visibility=True)
        self.meeting()
        result = self.write(1, self.write(1, kinds=outputs)["receipt"], kinds=outputs)
        saved = next(x for x in result["items"] if x["kind"] == "transcript")
        self._configure_vault(document_transcript=False, independent_transcript=True,
                              outputs=outputs, ack_local_visibility=True)
        self.write(1, kinds=outputs, status=403)
        item = self.write(None, kinds=["transcript"])["items"][0]
        self.assertEqual(("unchanged", saved["id"]), (item["state"], item["id"]))
        self.assertIn(saved["id"], [x["id"] for x in self.status()["items"]])
        path = self.base + "/exports/" + saved["id"]
        self.assertEqual(200, self.client.get(path, headers=self.h).status_code)
        self.client.application.config["WORKBENCH_SPEECH_TOKEN"] = "synthetic-open"
        def open_file():
            return self.client.post("/live/v2/vaults/" + self.vid + "/open-target",
                                    headers={**self.h, "X-ZSJH-Speech-Token": "synthetic-open"},
                                    json={"artifact_id": saved["id"]})
        self.assertEqual(200, open_file().status_code)
        self._configure_vault(outputs=["transcript"], ack_local_visibility=True)
        self.assertEqual([saved["id"]], [x["id"] for x in self.status()["items"]])
        self.assertEqual(200, open_file().status_code)
        self.assertEqual("unchanged", self.write(None, kinds=["transcript"])["items"][0]["state"])
        self.write(1, kinds=outputs, status=403)
        self._configure_vault(shared=True, ack_local_visibility=True)
        self.write(None, kinds=["transcript"], status=403)
        self.assertEqual(403, open_file().status_code)
        self.assertEqual(403, self.client.get(path, headers=self.h).status_code)
        self.assertNotIn(saved["id"], [x["id"] for x in self.status()["items"]])

    def test_manual_transcript_scope_is_separate_and_pins_the_displayed_target(self):
        args = dict(enabled=True, auto=True, outputs=["minutes"], ack_local_visibility=True)
        self._configure_vault(**args)
        args.update(outputs=["minutes", "transcript"], document_transcript=True)
        paired = self._configure_vault(**args)
        self.meeting()
        self.write(None, kinds=["transcript"], status=403)
        args.update(independent_transcript=True)
        with self.assertRaises(LiveError):
            self._configure_vault(**{**args, "ack_local_visibility": False})
        manual = self._configure_vault(**args)
        self.assertTrue(manual["independent_transcript"])
        self.assertTrue(manual["document_transcript"])
        with self.wb.store.read_transaction(fenced=True) as db:
            self.assertNotIn("transcript", self.wb.store._get(db, GRANT, self.vid)["auto_outputs"])
        body = dict(mode="preview", vault_id=self.vid, kinds=["transcript"], expected_epoch=paired["epoch"])
        def post():
            return self.client.post(self.base + "/exports", headers=self.h, json=body)

        self.assertEqual(409, post().status_code)
        body.update(expected_epoch=manual["epoch"])
        preview = post()
        self.assertEqual(200, preview.status_code, preview.json)
        body.update(mode="publish", receipt=preview.json["receipt"])
        self._configure_vault(independent_transcript=False, ack_local_visibility=True)
        self.assertEqual(409, post().status_code)
        self.write(None, kinds=["transcript"], status=403)
        self.write(1, kinds=["minutes", "transcript"])
        self.assertFalse(list(self.vault.rglob("*.md")))

    def test_lost_receipt_only_offers_confirmation_for_the_exact_original_page(self):
        self._configure_vault(enabled=True, outputs=["minutes"], document_auto=True, ack_local_visibility=True)
        self.meeting()
        preview = self.write(1)
        original = self.wb.store._put

        def crash(db, kind, key, row):
            if kind == ART and row.get("state") == "written":
                raise RuntimeError("receipt interrupted")
            original(db, kind, key, row)

        with patch.object(self.wb.store, "_put", side_effect=crash), self.assertRaises(RuntimeError):
            self.svc.export_request(self.owner, self.mid, {
                "vault_id": self.vid, "kinds": ["minutes"], "mode": "publish",
                "draft_revision": 1, "receipt": preview["receipt"],
            })
        page = self.vault / preview["items"][0]["path"]
        data = page.read_bytes()
        page.write_bytes(data + b"edit")
        self.assertEqual("pending", self.status()["documents"][0]["state"])
        page.write_bytes(data)
        self.assertEqual("outdated", self.status()["documents"][0]["state"])
        self.svc.after_document(self.owner, self.mid)
        self.assertEqual("outdated", self.status()["documents"][0]["state"])
        self.write(1, self.write(1)["receipt"])
        self.assertEqual("current", self.status()["documents"][0]["state"])
        self.assertEqual([page], list(self.vault.rglob("*.md")))
        self.assertEqual(data, page.read_bytes())

    def test_private_history_bindings_relocation_and_verified_id_stop_in_a_shared_vault(self):
        from live.obsidian_relations import projected

        (self.vault / "Vera").mkdir()
        outputs = ["minutes", "transcript"]
        # Even a pre-existing independent transcript permission cannot expose
        # the private attachment after the vault changes to shared.
        self._configure_vault(enabled=True, outputs=outputs, match_folders=["Vera"], ack_local_visibility=True)
        self._configure_vault(document_transcript=True, ack_local_visibility=True)
        self.meeting()
        saved = self.write(1, self.write(1, kinds=outputs)["receipt"], kinds=outputs)["items"]
        source_mid = self.mid
        source = self.base + "/vaults/" + self.vid
        endpoint = "/live/v2/vaults/" + self.vid
        self.meeting()
        target = self.base + "/vaults/" + self.vid

        def matches():
            return self.client.get(target + "/history?query=合成", headers=self.h).json

        def bindings():
            return self.client.get(target + "/bindings", headers=self.h).json["items"]

        def active():
            with self.wb.store.read_transaction(fenced=True) as db:
                vault = self.svc.grant(db, self.owner, self.vid)
                return projected(self.svc, db, self.owner, self.mid, vault)

        options = matches()
        choice = {"candidate": options["candidates"][0]["candidate"], "expected_epoch": options["epoch"],
                  "relation": "continues"}
        self.assertEqual(200, self.client.post(target + "/history", headers=self.h, json=choice).status_code)
        self.assertEqual(1, len(bindings()))
        self.assertEqual(1, len(active()))
        for item in saved:
            path = source + "/exports/" + item["id"] + "/relocation"
            self.assertEqual(200, self.client.get(path, headers=self.h).status_code)
            query = (self.vault / item["path"]).stem
            entity = self.client.post(endpoint + "/entities", headers=self.h, json={"query": query}).json
            link = {"candidate": entity["candidates"][0]["candidate"], "expected_epoch": entity["epoch"],
                    "query": query}
            self.assertEqual(200, self.client.post(target + "/bindings", headers=self.h, json=link).status_code)
        self.assertEqual(3, len(active()))
        self.svc.exclude(self.owner, source_mid, self.vid, True)
        self.assertFalse(bindings())
        self.assertFalse(active())
        self.svc.exclude(self.owner, source_mid, self.vid, False)
        self.assertEqual(3, len(active()))
        grant = self._configure_vault(shared=True, ack_local_visibility=True)
        self.assertIn("transcript", grant["outputs"])
        self.assertFalse(matches()["candidates"])
        self.assertFalse(bindings())
        self.assertFalse(active())
        self.base = source.split("/vaults/")[0]
        self.write(None, kinds=["transcript"], status=403)
        for item in saved:
            path = source + "/exports/" + item["id"] + "/relocation"
            self.assertEqual(403, self.client.get(path, headers=self.h).status_code)
            payload = {"artifact_id": item["id"], "expected_epoch": grant["epoch"], "confirmed_exact_page": True,
                       "uri": "obsidian://open?" + urlencode({"vault": "0123456789abcdef", "file": item["path"]})}
            verify = self.client.put(endpoint + "/verified-id", headers=self.h, json=payload)
            self.assertIn(verify.status_code, (403, 404))
            note = self.vault / item["path"]
            entities = self.client.post(endpoint + "/entities", headers=self.h, json={"query": note.stem})
            self.assertEqual(200, entities.status_code)
            self.assertFalse(entities.json["candidates"])
            self.assertTrue(note.exists())
        with self.wb.store.transaction() as db:
            self.svc.forget_meeting(db, source_mid, self.owner["project_id"])
        self.assertFalse(bindings())
        self.assertFalse(active())
        for item in saved:
            note = self.vault / item["path"]
            entities = self.client.post(endpoint + "/entities", headers=self.h, json={"query": note.stem})
            self.assertFalse(entities.json["candidates"])
            self.assertTrue(note.exists())

    def test_known_synced_location_cannot_be_declared_private(self):
        root = self.root / "Library" / "CloudStorage" / "TestVault"
        (root / ".obsidian").mkdir(parents=True)
        self.meeting()
        v = self.svc.select(self.owner, str(root))
        self.vid = v["id"]
        self.assertTrue(v["sync_location"])
        request = {"expected_epoch": v["epoch"], "enabled": True, "outputs": ["minutes"],
                   "ack_local_visibility": True, "shared": False}
        with self.assertRaises(LiveError):
            self.svc.configure(self.owner, self.vid, {**request, "document_auto": True})
        self.svc.configure(self.owner, self.vid, request)
        self.write(1, status=403)
        self.assertFalse(list(root.rglob("*.md")))

    def test_manual_wins_over_review_and_suggestion_and_same_series_advances_once(self):
        self._configure_vault(enabled=True, outputs=["minutes"], ack_local_visibility=True)
        self.meeting()
        first = self.write(1, self.write(1)["receipt"])["items"][0]
        self.edit()
        self.assertEqual("outdated", self.status()["documents"][0]["state"])
        self.review_friday()
        self.write(None, status=409)
        preview = self.write(2)
        self.assertIn("下周一", preview["items"][0]["content"])
        self.assertNotIn("周五提交", preview["items"][0]["content"])
        second = self.write(2, preview["receipt"])["items"][0]
        self.assertEqual(2, second["rev"])
        self.assertIn("周五提交", (self.vault / first["path"]).read_text())
        self.assertIn("下周一", (self.vault / second["path"]).read_text())
        for version, receipt in enumerate((first, second), 1):
            page = (self.vault / receipt["path"]).read_text()
            self.assertIn(f"# 合成周会 · 会议纪要 · 第 {version} 版\n", page)
            self.assertIn("执行前请[在 Vera 看当前版](vera://open/", page)
        self.assertEqual(preview["items"][0]["content"], (self.vault / second["path"]).read_text())
        self.wb.retry_summary(self.owner, self.mid, regenerate=True, v2=True, draft_only=True)
        self.wb.finish_summary(self.agent, self.wb.summary_work(self.agent), {"draft": "另一天。"})
        self.assertEqual("unchanged", self.write(3)["items"][0]["state"])
        self.assertEqual("current", self.status()["documents"][0]["state"])
        with self.wb.store.read_transaction(fenced=True) as db:
            rows = scoped(db, ART, self.owner, self.vid)
            self.assertEqual(1, len({r["series"] for r in rows}))
            self.assertEqual([1, 2], sorted(r["rev"] for r in rows))

    def test_legacy_auto_excludes_body_and_cannot_silently_expand_to_existing_meetings(self):
        self._configure_vault(enabled=True, auto=True, outputs=["minutes"], ack_local_visibility=True)
        self.meeting()
        with self.wb.store.transaction() as db:
            old = self.svc.grant(db, self.owner, self.vid)
            for key in ("document_auto", "document_auto_since", "document_transcript"):
                old.pop(key, None)
            self.wb.store._put(db, GRANT, self.vid, old)
        self.assertFalse(self.svc.list(self.owner)["vaults"][0]["document_auto"])
        self.svc.after_document(self.owner, self.mid)
        self.svc.after_minutes(self.owner, self.mid)
        with self.assertRaises(LiveError):
            self._configure_vault(document_auto=True)
        self._configure_vault(document_auto=True, ack_local_visibility=True)
        self.svc.after_document(self.owner, self.mid)
        self.assertFalse(list(self.vault.rglob("*.md")))
        self.meeting()
        self.svc.after_document(self.owner, self.mid)
        self.svc.after_document(self.owner, self.mid)
        self.assertEqual("current", self.status()["documents"][0]["state"])
        self.edit()
        self.svc.after_document(self.owner, self.mid)
        self.svc.after_minutes(self.owner, self.mid)
        self.assertEqual("outdated", self.status()["documents"][0]["state"])
        self.assertEqual(1, len(list(self.vault.rglob("*.md"))))

    def test_authorized_transcript_only_no_other_outputs(self):
        self._configure_vault(
            enabled=True, document_auto=True, outputs=["minutes", "transcript", "note", "audio"],
            ack_local_visibility=True,
        )
        self.meeting()
        self.write(1, kinds=["minutes", "transcript"], status=403)
        self.write(1, kinds=["minutes", "audio"], status=409)
        self.svc.after_document(self.owner, self.mid)
        self.assertEqual(["minutes"], [r["kind"] for r in self.status()["items"]])
        self._configure_vault(document_transcript=True, ack_local_visibility=True)
        self.meeting()
        self.svc.after_document(self.owner, self.mid)
        status = self.status()
        self.assertEqual(["minutes", "transcript"], sorted(r["kind"] for r in status["items"]))
        self.assertEqual("current", status["documents"][0]["transcript_state"])
        self.assertEqual("current", status["documents"][0]["state"])
        self.edit()
        kinds = ["minutes", "transcript"]
        preview = self.write(2, kinds=kinds)
        result = self.write(2, preview["receipt"], kinds=kinds)
        self.assertEqual(["written", "unchanged"], [i["state"] for i in result["items"]])

    def test_external_change_stops_auto_and_rechecks_preview_even_if_still_edited(self):
        self._configure_vault(enabled=True, document_auto=True, outputs=["minutes"], ack_local_visibility=True)
        self.meeting()
        self.svc.after_document(self.owner, self.mid)
        target = self.vault / self.status()["documents"][0]["path"]
        unchanged = target.read_bytes().replace(b"\n", b"\r\n")
        tmp = target.with_suffix(".tmp")
        tmp.write_bytes(unchanged)
        with target.open("rb"):
            os.replace(tmp, target)
        os.utime(target, None)
        self.assertEqual("current", self.status()["documents"][0]["state"])
        self.assertEqual("unchanged", self.write(1)["items"][0]["state"])
        target.write_bytes(unchanged + b"user")
        self.assertEqual("edited", self.status()["documents"][0]["state"])
        self.svc.after_document(self.owner, self.mid)
        self.assertEqual(1, len(list(self.vault.rglob("*.md"))))
        preview = self.write(1)
        self.assertTrue(preview["items"][0]["edited"])
        target.write_bytes(unchanged + b"user two")
        self.write(1, preview["receipt"], status=409)
        second = self.write(1, self.write(1)["receipt"])["items"][0]
        self.assertEqual(2, second["rev"])
        self.assertEqual(unchanged + b"user two", target.read_bytes())
        (self.vault / second["path"]).unlink()
        self.assertEqual("missing", self.status()["documents"][0]["state"])
        self.write(1, status=409)

    def test_single_automatic_target_and_shared_and_excluded_do_not_expose_receipts(self):
        self._configure_vault(enabled=True, document_auto=True, outputs=["minutes"], ack_local_visibility=True)
        self.meeting()
        another = self.root / "vaults" / "Other"
        (another / ".obsidian").mkdir(parents=True)
        v = self.svc.select(self.owner, str(another))
        with self.assertRaises(LiveError):
            self.svc.configure(self.owner, v["id"], {
                "expected_epoch": v["epoch"], "enabled": True, "document_auto": True,
                "outputs": ["minutes"], "ack_local_visibility": True,
            })
        self.svc.after_document(self.owner, self.mid)
        self.assertFalse(list(another.rglob("*.md")))
        first = self.status()["documents"][0]
        self.edit()
        preview = self.write(2)
        self.svc.exclude(self.owner, self.mid, self.vid, True)
        state = self.status()
        self.assertEqual("excluded", state["documents"][0]["state"])
        self.assertNotIn(first["path"], str(state))
        self.assertFalse(state["items"])
        with self.wb.store.read_transaction(fenced=True) as db:
            self.assertFalse(scoped(db, PREVIEW, self.owner, self.vid))
        self.write(2, preview["receipt"], status=404)
        self.svc.exclude(self.owner, self.mid, self.vid, False)
        v = self.svc.list(self.owner)["vaults"]
        epoch = next(g["epoch"] for g in v if g["id"] == self.vid)
        self.svc.configure(self.owner, self.vid, {
            "expected_epoch": epoch, "document_auto": False, "shared": True, "ack_local_visibility": True,
        })
        self.write(2, status=403)
        self.assertNotIn(first["path"], str(self.status()))
        self.assertTrue((self.vault / first["path"]).is_file())

    def test_busy_retry_rechecks_current_body_and_revocation(self):
        self._configure_vault(enabled=True, document_auto=True, outputs=["minutes"], ack_local_visibility=True)
        for change in ("none", "manual", "revoke"):
            self.meeting()
            with patch("live.obsidian_vault.exclusive_move", side_effect=OSError(errno.EBUSY, "busy")):
                self.svc.after_document(self.owner, self.mid)
            status = self.status()
            self.assertEqual("pending", status["documents"][0]["state"])
            due = status["retries"][0]["due"]
            if change == "manual":
                self.edit()
            elif change == "revoke":
                self._configure_vault(document_auto=False, ack_local_visibility=True)
            obsidian_retry.step(self.svc, now=due)
            self.assertEqual(1, len(list(self.vault.rglob("*.md"))))
            if change == "none":
                self.assertEqual("current", self.status()["documents"][0]["state"])
            if change == "revoke":
                self.assertEqual([], self.status()["retries"])
        self.assertFalse(list(self.vault.rglob(".vera-*.tmp")))

    def test_inflight_revocation_leaves_no_private_bytes_in_the_vault(self):
        self._configure_vault(enabled=True, document_auto=True, outputs=["minutes"], ack_local_visibility=True)
        self.meeting()
        original = self.wb.store._put
        revoked = []

        def revoke():
            self._configure_vault(document_auto=False, ack_local_visibility=True)
            revoked.append(True)

        def put(db, kind, key, row):
            original(db, kind, key, row)
            if kind == ART and row.get("phase") == "publishing":
                self.wb.store.notify_after_commit(db, revoke)

        with patch.object(self.wb.store, "_put", side_effect=put):
            self.svc.after_document(self.owner, self.mid)
        self.assertTrue(revoked)
        self.assertFalse(list(self.vault.rglob("*.md")))
        self.assertFalse(list(self.vault.rglob(".vera-*.tmp")))
        self.assertFalse(self.status()["retries"])
        self.assertEqual("not_saved", self.status()["documents"][0]["state"])
        self.write(1, self.write(1)["receipt"])
        self.assertEqual("current", self.status()["documents"][0]["state"])

    def test_failure_before_stage_allocation_releases_reservation_for_retry_or_manual(self):
        self._configure_vault(enabled=True, document_auto=True, outputs=["minutes"], ack_local_visibility=True)
        folder = VaultFS.folder

        def busy_folder(fs, relative=None, *, create=False):
            if create:
                raise OSError(errno.EBUSY, "busy folder")
            return folder(fs, relative, create=create)

        for where in ("folder", "busy", "denied"):
            with self.subTest(where=where):
                self.meeting()
                fail = (patch.object(VaultFS, "folder", busy_folder) if where == "folder" else
                        patch.object(VaultFS, "allocate_stage", side_effect=OSError(
                            errno.EACCES if where == "denied" else errno.EBUSY, "stage unavailable")))
                with fail:
                    self.svc.after_document(self.owner, self.mid)
                status = self.status()
                self.assertFalse(status["items"])
                if where == "denied":
                    self.assertEqual("not_saved", status["documents"][0]["state"])
                    self.assertFalse(status["retries"])
                    self.write(1, self.write(1)["receipt"])
                else:
                    self.assertEqual("pending", status["documents"][0]["state"])
                    self.assertTrue(obsidian_retry.step(self.svc, now=status["retries"][0]["due"]))
                self.assertEqual("current", self.status()["documents"][0]["state"])
                self.assertFalse(self.status()["retries"])
                self.assertFalse(list(self.vault.rglob(".vera-*.tmp")))
        self.assertEqual(3, len(list(self.vault.rglob("*.md"))))

    def test_allocation_error_after_an_unidentified_file_appears_is_not_retried(self):
        self._configure_vault(enabled=True, document_auto=True, outputs=["minutes"], ack_local_visibility=True)
        self.meeting()

        def interrupted(fd, name):
            (self.vault / "Vera" / name).write_bytes(b"unknown")
            raise OSError(errno.EBUSY, "unknown allocation")

        with patch.object(VaultFS, "allocate_stage", side_effect=interrupted):
            self.svc.after_document(self.owner, self.mid)
        self.assertEqual([b"unknown"], [p.read_bytes() for p in self.vault.rglob(".vera-*.tmp")])
        self.assertFalse(self.status()["retries"])
        self.assertEqual("pending", self.status()["documents"][0]["state"])
        self.assertFalse(list(self.vault.rglob("*.md")))

    def test_manual_update_after_busy_auto_is_not_permanently_blocked(self):
        self._configure_vault(enabled=True, document_auto=True, outputs=["minutes"], ack_local_visibility=True)
        self.meeting()
        with patch("live.obsidian_vault.exclusive_move", side_effect=OSError(errno.EBUSY, "busy")):
            self.svc.after_document(self.owner, self.mid)
        due = self.status()["retries"][0]["due"]
        self.edit()
        self.assertEqual("not_saved", self.status()["documents"][0]["state"])
        item = self.write(2, self.write(2)["receipt"])["items"][0]
        self.assertFalse(obsidian_retry.step(self.svc, now=due))
        self.assertIn("下周一", (self.vault / item["path"]).read_text())
        self.assertEqual(1, len(list(self.vault.rglob("*.md"))))

    def test_busy_result_with_an_externally_changed_stage_never_gets_cleaned_or_replayed(self):
        self._configure_vault(enabled=True, document_auto=True, outputs=["minutes"], ack_local_visibility=True)
        self.meeting()

        def busy(fd, source, destination):
            (self.vault / "Vera" / source).write_bytes(b"external edit")
            raise OSError(errno.EBUSY, "busy")

        with patch("live.obsidian_vault.exclusive_move", side_effect=busy):
            self.svc.after_document(self.owner, self.mid)
        status = self.status()
        self.assertFalse(status["retries"])
        self.assertEqual("pending", status["documents"][0]["state"])
        self.assertEqual([b"external edit"], [p.read_bytes() for p in self.vault.rglob(".vera-*.tmp")])
        self.assertFalse(list(self.vault.rglob("*.md")))
