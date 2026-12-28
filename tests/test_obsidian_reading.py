"""Synthetic reading exports in a temporary vault, never the user's installation."""

import unittest

from live.obsidian_render import opaque, render
from live.obsidian_vault import ART
from live.store import LiveError


class ReadingExportTests(unittest.TestCase):
    def setUp(self):
        from tests.test_obsidian_vault import SyntheticVaultServiceTests

        self.case = c = SyntheticVaultServiceTests()
        self.addCleanup(c.doCleanups)
        c.setUp()
        c.configure(enabled=True, outputs=["minutes", "transcript"], ack_local_visibility=True)
        segment = {
            "id": "s-1", "type": "transcript.final", "revision": 1,
            "source": "file", "capture_epoch": "a", "event_seq": 1,
            "audio_start_ms": 77000, "received_at": 1000, "text": "测试版本",
        }
        with c.store.transaction() as db:
            c.store._put(db, "wb_segment", c.mid + ":s-1", segment)
            m = c.store._get(db, "wb_meeting", c.mid)
            m["capture_epochs"] = {"e": {"state": "with_gaps"}}
            c.store._put(db, "wb_meeting", c.mid, m)
        c.fact["source_refs"][0].update(start_ms=77000, quote="测试版本")
        self.keys = dict(vault_id=c.vid, kinds=["minutes", "transcript"])
        self.token = opaque(c.vid, c.mid, "s-1", 1, "source")

    def test_compact_export_carries_statuses_and_never_creates_unassigned_tasks(self):
        statuses = ["assigned", "done", "conditional", "proposed", "disputed", "stated"]
        rows = [
            {
                "id": str(i), "kind": "action", "status": status,
                "text": f"提交第{i}份材料", "fields": {"deliverable": f"提交第{i}份材料"},
                "source_refs": self.case.fact["source_refs"],
            }
            for i, status in enumerate(statuses)
        ]
        disputed = dict(self.case.fact, text="取消评审", kind="decision", status="disputed")
        body, anchors, _ = render(
            {
                "title": "合成", "complete": True, "transcript_gaps": True,
                "sections": {
                    "actions": rows, "decisions": [disputed], "overview": [disputed],
                    "focus": [disputed], "sources": [dict(disputed, kind="source")],
                },
            },
            mid="m", vault=dict(id="v", writer="w", template="project", quotes=False),
            series="s", rev=1, kind="minutes", source=1, path="示例/测试.md",
            clock="now", allow_new_tasks=True,
        )
        self.assertEqual(body.count("- [ ] "), 1)
        self.assertEqual(len(anchors), 1)
        self.assertIn("已完成", body)
        self.assertEqual(body.count("取消评审"), 1)
        self.assertIn("待核实", body)
        self.assertIn("缺口", body)
        self.assertNotIn("## 依据与原话", body)
        self.assertNotIn("尚无有据条目", body)
        self.assertNotIn("测试版本", body)

    def test_completing_merged_assignment_does_not_open_another_checkbox(self):
        c = self.case
        task = dict(c.tasks[0], kind="action", status="assigned", text="提交季度报告",
                    roles={"lead": "甲"}, fields={"deliverable": "提交季度报告"},
                    source_refs=c.fact["source_refs"])
        duplicate = dict(task, id="T2", text="甲负责提交季度报告")
        c.tasks = [task, duplicate]
        first = c.publish(kinds=["minutes"])[0]
        self.assertEqual((c.vault / first["path"]).read_text().count("- [ ] "), 1)
        task.update(status="done", field_revisions={"status": {"original_value": "assigned"}})
        c.rev += 1
        for pair in ([task, duplicate], [duplicate, task]):
            c.tasks = pair
            body = c.publish("preview", ["minutes"])[0]["content"]
            self.assertIn("已完成", body)
            self.assertNotIn("- [ ] ", body)

    def test_disputed_duplicate_does_not_reappear_as_personal_task(self):
        c = self.case
        c.configure(outputs=["minutes", "personal"], ack_local_visibility=True)
        base = dict(c.tasks[0], kind="action", status="assigned", fields={"deliverable": "组织试点复盘"},
                    source_refs=c.fact["source_refs"])
        c.tasks = [base, dict(base, id="T2", status="disputed")]
        minute, personal = c.publish("preview")
        self.assertIn("待确认", minute["content"])
        for doc in (minute, personal):
            self.assertNotIn("- [ ] ", doc["content"])

    def test_metric_table_links_escape_pipes_and_show_only_supported_comparisons(self):
        c = self.case
        c.fact.update(
            kind="material", status="stated", text="首屏耗时从320毫秒降到180毫秒。",
            fields={"subject": "首屏耗时", "prior": "320毫秒", "quantity": "180毫秒"},
        )
        c.fact["source_refs"][0]["quote"] = c.fact["text"]
        c.fact["field_sources"] = {k: c.fact["source_refs"] for k in c.fact["fields"]}
        with c.store.transaction() as db:
            seg = c.store._get(db, "wb_segment", c.mid + ":s-1")
            c.store._put(db, "wb_segment", c.mid + ":s-1", dict(seg, text=c.fact["text"]))
        md = c.publish("preview", self.keys["kinds"])[0]["content"]
        self.assertIn("## 关键数据", md)
        self.assertIn("| 指标 | 原值 | 记录值 | 变化 | 原话 |", md)
        self.assertIn("| 首屏耗时 | 320毫秒 | 180毫秒 | −140毫秒 |", md)
        self.assertIn("#^s-" + self.token + r"\|01:17]]", md)

    def test_same_batch_links_only_to_verified_transcript_revision(self):
        c = self.case
        preview = c.service.export_request(c.owner, c.mid, dict(self.keys, mode="preview"))
        minute, transcript = preview["items"]
        link = "[[" + transcript["path"].removesuffix(".md") + "#^s-" + self.token + "|01:17]]"
        self.assertIn(link, minute["content"])
        self.assertIn("缺口", transcript["content"])
        self.assertIn(" ^s-" + self.token, transcript["content"])
        out = c.service.export_request(
            c.owner, c.mid, dict(self.keys, mode="publish", receipt=preview["receipt"])
        )
        for sample, result in zip(preview["items"], out["items"], strict=True):
            self.assertEqual(sample["content"], (c.vault / result["path"]).read_text())
        self.assertEqual(c.publish(kinds=["minutes"])[0]["state"], "unchanged")
        c.rev += 1
        c.fact["text"] = "修订版"
        self.assertIn(link, c.publish("preview", ["minutes"])[0]["content"])
        page = c.vault / transcript["path"]
        page.write_text(page.read_text().replace(" ^s-" + self.token, ""))
        fallback = c.publish("preview", ["minutes"])[0]["content"]
        self.assertNotIn("#^s-", fallback)
        self.assertIn("[01:17](vera://", fallback)

    def test_standalone_measurement_shows_no_phantom_comparison(self):
        c = self.case
        c.fact.update(
            kind="material", status="stated", text="导入成功率为百分之九十。",
            topic="导入成功率", fields={"quantity": "百分之九十"},
        )
        c.fact["source_refs"][0]["quote"] = c.fact["text"]
        c.fact["field_sources"] = {"quantity": c.fact["source_refs"]}
        md = c.publish("preview", ["minutes"])[0]["content"]
        self.assertIn("| 指标 | 记录值 | 原话 |", md)
        self.assertIn("| 导入成功率 | 90% |", md)
        self.assertNotIn("| 原值 |", md)

    def test_missing_revised_and_revoked_transcript_do_not_supply_links(self):
        c = self.case
        md = c.publish("preview", ["minutes"])[0]["content"]
        self.assertNotIn("#^s-", md)
        page = c.vault / c.publish(kinds=["transcript"])[0]["path"]
        args = dict(vault_id=c.vid, kinds=["minutes"])
        prev = c.service.export_request(c.owner, c.mid, dict(args, mode="preview"))
        self.assertIn("#^s-", prev["items"][0]["content"])
        with c.store.transaction() as db:
            seg = c.store._get(db, "wb_segment", c.mid + ":s-1")
            c.store._put(db, "wb_segment", c.mid + ":s-1", dict(seg, revision=2))
        with self.assertRaises(LiveError):
            c.service.export_request(c.owner, c.mid, dict(args, mode="publish", receipt=prev["receipt"]))
        self.assertNotIn("#^s-", c.publish("preview", ["minutes"])[0]["content"])
        with c.store.transaction() as db:
            c.store._put(db, "wb_segment", c.mid + ":s-1", seg)
        c.configure(outputs=["minutes"], ack_local_visibility=True)
        self.assertNotIn("#^s-", c.publish("preview", ["minutes"])[0]["content"])
        self.assertTrue(page.exists())

    def test_same_revision_manual_format_upgrade_keeps_original_checked_task(self):
        c = self.case
        first = c.publish(kinds=["minutes"])[0]
        with c.store.transaction() as db:
            row = c.store._get(db, ART, first["id"])
            row.pop("reading_version", None)
            c.store._put(db, ART, first["id"], row)
        url = f"/live/v2/meetings/{c.mid}/exports"
        self.assertEqual(c.client.get(url).json["items"][0]["reading_version"], 0)
        original = c.vault / first["path"]
        edited = original.read_text().replace("- [ ] ", "- [x] ") + "\n批注"
        original.write_text(edited)
        second = c.publish(kinds=["minutes"])[0]
        self.assertEqual(second["rev"], 2)
        self.assertEqual(original.read_text(), edited)
        fresh = (c.vault / second["path"]).read_text()
        self.assertIn("首次任务位置", fresh)
        self.assertNotIn("- [ ] ", fresh)
        self.assertEqual(c.publish(kinds=["minutes"])[0]["state"], "unchanged")

    def test_overflow_assignments_preserve_conditions_owner_due_and_source_without_tasks(self):
        from live.minutes_service import render as document
        c = self.case
        rows = [dict(c.tasks[0], id=f"f{i}", kind="action", status="conditional",
                     text="进行验收", fields={"condition": f"收到样机第{i}批", "due": "周五"},
                     roles={"team": "交付组"}, source_refs=c.fact["source_refs"]) for i in range(9)]
        c.tasks = rows
        md = c.publish("preview", ["minutes"])[0]["content"]
        local = document(dict(title="样机", revision=1, sections={"actions": rows}))
        for body in (local, md):
            self.assertIn("另有 3 项待确认", body)
            self.assertNotIn("- [ ] ", body)
            last = next(line for line in body.splitlines() if "收到样机第8批" in line)
            for word in ("收到样机", "交付组", "周五", "01:17"):
                self.assertIn(word, last)

    def test_upgrade_both_old_receipts_reuses_existing_verified_transcript_blocks(self):
        c = self.case
        with c.store.transaction() as db:
            meeting = c.store._get(db, "wb_meeting", c.mid)
            meeting.pop("capture_epochs", None)
            c.store._put(db, "wb_meeting", c.mid, meeting)
        minutes = c.publish(kinds=["minutes"])[0]
        transcript = c.publish(kinds=["transcript"])[0]
        original = (c.vault / transcript["path"]).read_bytes()
        with c.store.transaction() as db:
            for old in (minutes, transcript):
                receipt = c.store._get(db, ART, old["id"])
                receipt.pop("reading_version")
                c.store._put(db, ART, old["id"], receipt)
        fresh, retained = c.publish(kinds=["minutes", "transcript"])
        self.assertEqual(fresh["rev"], 2)
        self.assertEqual(retained["state"], "unchanged")
        self.assertEqual((c.vault / transcript["path"]).read_bytes(), original)
        self.assertIn(" ^s-" + self.token, original.decode())
        self.assertIn("#^s-" + self.token, (c.vault / fresh["path"]).read_text())

    def test_automatic_sync_does_not_upgrade_old_layout_in_background(self):
        c = self.case
        c.configure(auto=True, ack_local_visibility=True)
        first = c.publish(kinds=["minutes"])[0]
        c.publish(kinds=["transcript"])
        with c.store.transaction() as db:
            row = c.store._get(db, ART, first["id"])
            row.pop("reading_version")
            c.store._put(db, ART, first["id"], row)
            meeting = c.store._get(db, "wb_meeting", c.mid)
            meeting["created_at"] = c.service.grant(db, c.owner, c.vid)["auto_since"] + 1
            c.store._put(db, "wb_meeting", c.mid, meeting)
        background = c.service.after_minutes(c.owner, c.mid)[0]
        self.assertTrue(background["complete"])
        self.assertEqual([it["state"] for it in background["items"]], ["unchanged", "unchanged"])
        manual = c.publish(kinds=["minutes"])[0]
        self.assertEqual(manual["rev"], 2)
        self.assertIn("#^s-", (c.vault / manual["path"]).read_text())
