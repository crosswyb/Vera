"""Synthetic, in-process, no transport. Check the isolated local-material API and its lifetime."""
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from tests.workbench_search_fixture import create_app
from live.store import LiveStore
from live.feishu_sync import FeishuSync
from live.source_reader import Researcher
from live.workbench_runtime import TextModel


class LocalMaterialsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "synthetic.sqlite"
        self.app = create_app(self.path, {
            "TESTING": True,
            "WORKBENCH_ROOT": self.root / "meetings",
            "WORKBENCH_SETTINGS_PATH": self.root / "settings.json",
            "WORKBENCH_CAPABILITIES": {"model_enabled": True, "search_enabled": True},
        })
        self.wb = self.app.extensions["workbench"]
        self.store = self.wb.store
        self.addCleanup(self.store.close)
        self.store.seed(fixture=True)
        self.owner = self.store.authenticate("fixture-owner-0")
        self.client = self.app.test_client()
        self.mid = self.create_meeting()
        self.url = f"/live/v2/meetings/{self.mid}/references"

    def request(self, method, path, status=200, *, token="fixture-owner-0", **opts):
        res = self.client.open(path, method=method, headers={"Authorization": "Bearer " + token}, **opts)
        self.assertEqual(res.status_code, status, res.get_json())
        return res.get_json()

    def create_meeting(self, enabled=True):
        caps = self.request("GET", "/live/v2/home")["capabilities"]
        return self.request("POST", "/live/v2/meetings", 201, json={
            "title": "合成资料测试", "data_scope": "synthetic",
            "permissions": {"model": enabled, "search": enabled, "auto_search": enabled,
                            "model_recipient": caps["model_consent"]["recipient_id"] if enabled else None,
                            "search_recipient": caps["search_consent"]["recipient_id"] if enabled else None},
        })["id"]

    def attach(self, status=201, token="fixture-owner-0", url=None):
        text = "# 指标 LOC117\n星桥网关 BODY418 的指标。\n# 维保\n星桥维保期 QUOTE319。"
        return self.request("POST", url or self.url, status, token=token,
                            data={"file": (io.BytesIO(text.encode()), "资料FILE442.md")})

    def search(self, query, url=None):
        return self.request("POST", (url or self.url)+"/search", json={"query": query})["hits"]

    @patch("live.feishu_sync.FeishuSync.enqueue_saved")
    @patch("live.source_reader.TavilySearch.search")
    @patch("live.source_reader.DeepSeekSearch.search")
    @patch("live.workbench_runtime.TextModel.call")
    def test_local_lookup_never_submits_external_work_or_populates_general_history(self, *sinks):
        for enabled in (True, False):
            mid = self.mid if enabled else self.create_meeting(False)
            url = f"/live/v2/meetings/{mid}/references"
            doc = self.attach(url=url)
            self.assertEqual(len(self.search("星桥", url)), 2)
            hit, = self.search("星桥网关", url)
            self.assertIn("LOC117", hit["locator_label"])
            self.assertIn("BODY418", hit["text"])
            self.assertEqual(self.search("没有找到", url), [])
            self.assertEqual(self.search("QUERY652", url), [])
            self.assertEqual(self.search("星桥网关", url), [hit])
            chunk_path = url + "/" + doc["doc_id"] + "/chunks/" + hit["chunk_id"]
            self.assertEqual(len(self.request("GET", chunk_path)["chunks"]), 2)
            snap = self.request("GET", f"/live/v2/meetings/{mid}/snapshot")
            with self.store.read_transaction() as db:
                public = [snap] + [row[0] for row in db.execute("SELECT data FROM events UNION ALL SELECT data FROM records")]
                for tag in ("FILE442", "BODY418", "LOC117", "QUOTE319", "QUERY652"):
                    self.assertNotIn(tag, json.dumps(public))
            self.request("DELETE", url + "/" + doc["doc_id"], json={})
            self.request("GET", chunk_path, 404)
            self.assertEqual(self.search("星桥", url), [])
        for sink in sinks:
            sink.assert_not_called()

    def test_attachment_index_maintenance_keeps_live_passages_and_pending_is_durable(self):
        from filelock import FileLock

        from live.workbench_cli import maintain_local_material_index

        removed = self.attach()
        kept = self.request("POST", self.url, 201,
                            data={"file": (io.BytesIO(b"Retained passage."), "retained.txt")})
        self.assertFalse(self.request("GET", "/live/v2/storage")["attachment_index_maintenance_pending"])
        deleted = self.request("DELETE", self.url + "/" + removed["doc_id"], json={})
        self.assertTrue(deleted["attachment_index_maintenance_pending"])
        self.assertEqual(maintain_local_material_index(self.path, dry_run=True)["state"], "pending")
        with FileLock(str(self.path) + ".workbench-runtime.lock", timeout=0):
            with self.assertRaises(SystemExit):
                maintain_local_material_index(self.path)
        self.assertEqual(maintain_local_material_index(self.path)["state"], "active_meeting")
        with self.store.transaction() as db:
            meeting = self.store._get(db, "wb_meeting", self.mid)
            self.store._put(db, "wb_meeting", self.mid, {**meeting, "state": "ended"})
        self.store.close()
        self.assertEqual(maintain_local_material_index(self.path)["state"], "maintained")
        self.assertEqual(maintain_local_material_index(self.path, dry_run=True)["state"], "not_needed")
        with self.store.read_transaction(fenced=True) as db:
            self.assertEqual(db.execute("SELECT doc_id FROM wb_local_material").fetchone()[0], kept["doc_id"])
            matches = db.execute("SELECT doc_id FROM wb_local_passage WHERE text MATCH ?", ('"Retained"',)).fetchall()
        self.assertEqual([row[0] for row in matches], [kept["doc_id"]])

    def test_cross_meeting_role_and_request_boundaries(self):
        doc = self.attach()
        self.attach(409)
        self.attach(403, "fixture-member-1")
        self.request("GET", self.url, 403, token="fixture-agent-3")
        self.request("GET", self.url, 403, environ_overrides={"REMOTE_ADDR": "192.0.2.1"})
        self.request("POST", self.url, 415, json={})
        self.request("POST", self.url+"/search", 400, json={"query": "", "model": True})
        self.request("POST", self.url+"/search", 413, json={"query": "x"*70000})
        other = f"/live/v2/meetings/{self.create_meeting()}/references"
        self.assertEqual(self.search("星桥", other), [])
        self.request("DELETE", other+"/"+doc["doc_id"], 404, json={})
        self.request("GET", other+"/"+doc["doc_id"]+"/chunks/c-0000", 404)
        self.assertEqual(len(self.search("星桥")), 2)
        self.assertFalse(list((self.root/"meetings").rglob("*FILE442*")))

    def test_removal_during_read_and_reimport_do_not_revive_old_passage(self):
        doc = self.attach()
        service = self.wb.local_materials
        original = service.list_for_meeting
        def replace(principal, mid):
            service.delete(principal, mid, doc["doc_id"])
            service.attach(principal, mid, doc["file_name"], "替换资料".encode())
            return original(principal, mid)
        with patch.object(service, "list_for_meeting", side_effect=replace):
            stale = self.request("POST", self.url + "/search", 409, json={"query": "星桥网关"})
            self.assertNotIn("hits", stale)
            self.assertNotIn("FILE442", json.dumps(stale))
        self.assertEqual(self.search("星桥"), [])
        self.assertNotEqual(self.search("替换")[0]["doc_id"], doc["doc_id"])
        self.request("DELETE", self.url+"/"+doc["doc_id"], 404, json={})
        self.assertEqual(len(self.search("替换")), 1)
        self.request("DELETE", f"/live/v2/meetings/{self.mid}", json={"confirmation": self.mid})
        self.store.close()
        reopened = LiveStore(self.path)
        self.addCleanup(reopened.close)
        with reopened.read_transaction(fenced=True) as db:
            for table in ("wb_local_passage", "wb_local_material"):
                self.assertEqual(db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0], 0)

    def test_restored_marked_jobs_fail_before_model_search_or_sync_on_every_attempt(self):
        model, search = Mock(), Mock()
        researcher = Researcher(search, model)
        self.addCleanup(researcher.close)
        meeting = {"data_scope": "synthetic"}
        for marker in (
            {"reference_documents": ["FILE442.md"]},
            {"reference_chunks": [{"text": "BODY418"}]},
            {"previous_turns": [{"citations": [{"anchor_kind": "document"}]}]},
            {"result": {"sources": [{"kind": "reference_doc"}]}},
            {"local_material_only": True, "public_query": "QUERY652"},
            {"hits": [{"doc_id": "local-123"}]},
        ):
            for _ in range(2):
                with self.assertRaisesRegex(ValueError, "本机资料"):
                    TextModel.call(model, "fixture", marker)
                with self.assertRaisesRegex(ValueError, "本机资料"):
                    researcher.run(meeting, marker, lambda _: None)
                self.assertFalse(FeishuSync._shareable(None, None, meeting, marker))
        self.assertFalse(model.mock_calls)
        self.assertFalse(search.mock_calls)
        self.assertTrue(FeishuSync._shareable(None, None, meeting, {"title": "独立公开问题"}))

    def test_pdf_coverage_persists_and_deleted_material_has_no_note(self):
        from tests.test_reference_parser import _make_text_pdf
        pdf = _make_text_pdf(["Trackable sentence", ""])
        item = self.request("POST", self.url, 201, data={"file": (io.BytesIO(pdf), "partial.pdf")})
        self.assertIn("第 2 页未提取到文字", item["extraction_note"])
        self.assertEqual(self.request("GET", self.url)["references"], [item])
        self.assertEqual(self.search("Trackable")[0]["locator_label"], "第 1 页")
        self.request("DELETE", self.url + "/" + item["doc_id"], json={})
        self.assertEqual(self.request("GET", self.url)["references"], [])

    def test_early_schema_keeps_its_data_and_marks_unknown_pdf_coverage(self):
        import sqlite3
        legacy = self.root / "legacy.sqlite"
        with sqlite3.connect(legacy) as db:
            db.execute("""CREATE TABLE wb_local_material(doc_id TEXT PRIMARY KEY, meeting_id TEXT,
                        file_name TEXT, chunk_count INTEGER, created_at REAL)""")
            db.execute("INSERT INTO wb_local_material VALUES('local-test','meeting','sample.PDF',1,0)")
        for _ in range(2):
            store = LiveStore(legacy)
            with store.read_transaction(fenced=True) as db:
                record = db.execute("SELECT * FROM wb_local_material").fetchone()
                self.assertEqual(record['file_name'], "sample.PDF")
                self.assertIn("未记录逐页", record['extraction_note'])
            store.close()

    def test_cjk_compatibility_pdf_has_searchable_normalized_page(self):
        from pypdf import PdfWriter
        from pypdf.generic import DecodedStreamObject, NameObject
        from tests.test_reference_parser import _make_text_pdf

        writer = PdfWriter(clone_from=io.BytesIO(_make_text_pdf(["", "AB"])))
        font = writer.pages[1]["/Resources"]["/Font"]["/F1"]
        mapping = DecodedStreamObject()
        mapping.set_data(b"1 begincodespacerange\n<00> <FF>\nendcodespacerange\n"
                         b"2 beginbfchar\n<41> <2F00>\n<42> <F900>\nendbfchar\n")
        font[NameObject("/ToUnicode")] = writer._add_object(mapping)
        pdf = io.BytesIO()
        writer.write(pdf)
        pdf.seek(0)
        doc = self.request("POST", self.url, 201, data={"file": (pdf, "compatibility.pdf")})
        self.assertIn("第 1 页未提取到文字", doc["extraction_note"])
        hit, = self.search("一豈")
        self.assertEqual(hit["locator_label"], "第 2 页")
        path = self.url + "/" + doc["doc_id"] + "/chunks/" + hit["chunk_id"]
        self.assertEqual(self.request("GET", path)["chunks"][0]["text"], "一豈")

    @patch("socket.socket.connect")
    @patch("live.feishu_sync.FeishuSync.enqueue_saved")
    @patch("live.source_reader.TavilySearch.search")
    @patch("live.source_reader.DeepSeekSearch.search")
    @patch("live.workbench_runtime.TextModel.call")
    def test_html_static_passages_are_local_scoped_deletable_and_not_a_resource_loader(self, *sinks):
        raw = (b'<h1>Scope</h1>\n<p onclick="secret()">ALPHA<a href="file:///secret"> scope</a></p>'
               b'<img src="https://example.invalid/secret"><iframe>secret</iframe>'
               b'<script src="https://example.invalid/secret">secret()</script>')
        doc = self.request("POST", self.url, 201, data={"file": (io.BytesIO(raw), "sample.html")})
        self.request("POST", self.url, 422, data={"file": (io.BytesIO(b"<script>secret()</script>"), "empty.htm")})
        self.request("POST", self.url, 400, data={"file": (io.BytesIO(b"secret"), "other.exe")})
        self.assertEqual(self.search("secret"), [])
        result = self.request("POST", self.url + "/search", json={"query": "ALPHA"})
        self.assertEqual(result["references"], [doc])
        hit, = result["hits"]
        self.assertIn("Scope · 第 2 段", hit["locator_label"])
        path = self.url + "/" + doc["doc_id"] + "/chunks/" + hit["chunk_id"]
        self.assertEqual(self.request("GET", path)["chunks"][1]["text"], "ALPHA scope")
        self.assertEqual(self.search("ALPHA", f"/live/v2/meetings/{self.create_meeting()}/references"), [])
        self.request("DELETE", self.url + "/" + doc["doc_id"], json={})
        self.request("GET", path, 404)
        self.assertEqual(self.search("ALPHA"), [])
        for sink in sinks:
            sink.assert_not_called()

    def test_scope_change_after_first_thirty_hits_does_not_report_false_miss(self):
        many = self.request("POST", self.url, 201,
                            data={"file": (io.BytesIO(b"<p>TARGET</p>" * 35), "many.htm")})
        keep = self.request("POST", self.url, 201, data={"file": (io.BytesIO(b"TARGET"), "keep.txt")})
        service = self.wb.local_materials
        original = service.list_for_meeting

        def remove_first(principal, mid):
            service.delete(principal, mid, many["doc_id"])
            return original(principal, mid)

        with patch.object(service, "list_for_meeting", side_effect=remove_first):
            stale = self.request("POST", self.url + "/search", 409, json={"query": "TARGET"})
            self.assertNotIn("hits", stale)
        self.assertEqual([hit["doc_id"] for hit in self.search("TARGET")], [keep["doc_id"]])

    def test_duplicate_is_refused_before_parsing_and_racing_new_name_is_checked_again(self):
        from live.reference_parser import parse_reference_document

        doc = self.attach()
        with patch("live.meeting_references.parse_reference_document") as parser:
            self.attach(409)
            parser.assert_not_called()
        self.request("DELETE", self.url + "/" + doc["doc_id"], json={})
        parsed = parse_reference_document("other.txt", b"FIRST")
        with patch("live.meeting_references.parse_reference_document", return_value=parsed) as parser:
            def add_other(name, raw):
                parser.side_effect = None
                self.request("POST", self.url, 201, data={"file": (io.BytesIO(b"FIRST"), name)})
                return parse_reference_document(name, raw)
            parser.side_effect = add_other
            self.request("POST", self.url, 409, data={"file": (io.BytesIO(b"SECOND"), "other.txt")})
        self.assertEqual(len(self.search("FIRST")), 1)
        self.assertEqual(self.search("SECOND"), [])

    def test_meeting_removed_during_parse_cannot_receive_a_late_attachment(self):
        from live.reference_parser import parse_reference_document

        def remove_meeting(name, raw):
            parsed = parse_reference_document(name, raw)
            self.request("DELETE", f"/live/v2/meetings/{self.mid}", json={"confirmation": self.mid})
            return parsed

        with patch("live.meeting_references.parse_reference_document", side_effect=remove_meeting):
            self.request("POST", self.url, 404, data={"file": (io.BytesIO(b"<p>test</p>"), "late.html")})
        with self.store.read_transaction(fenced=True) as db:
            for table in ("wb_local_passage", "wb_local_material"):
                self.assertFalse(db.execute(f"SELECT 1 FROM {table} WHERE meeting_id=?", (self.mid,)).fetchone())
