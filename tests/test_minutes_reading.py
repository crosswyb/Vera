"""Synthetic regression cases for short minutes and editable source detail."""

from copy import deepcopy
import unittest

from live.minutes_service import render
from live.minutes_reading import reading_sections, reading_payload, task_eligible


def fact(fid, kind, text, status="stated", *, sid=None, fields=None, **extra):
    return {
        "id": fid, "text": text, "topic": "季度巡检", "kind": kind, "status": status,
        "fields": fields or {}, "roles": {},
        "source_refs": [{"segment_id": sid or fid, "revision": 1,
                         "quote": text, "start_ms": 3000}],
        **extra,
    }


class ReadingTests(unittest.TestCase):
    def test_partial_numbers_in_existing_materials_are_not_metrics(self):
        for text, value in (("预算150万元", "50万元"), ("耗时1.5秒", "5秒"),
                            ("预算一百五十万元", "五十万元"), ("比例25%", "25")):
            item = fact("m", "material", text, fields={"quantity": value})
            item["field_sources"] = {"quantity": item["source_refs"]}
            self.assertFalse(reading_sections({"materials": [item]})["metrics"], text)

    def test_one_utterance_can_assign_distinct_work_and_report_equal_measurements(self):
        actions = [
            fact(str(i), "action", text, "assigned", sid="s", fields={"deliverable": text})
            for i, text in enumerate(("提交报告", "提交报告附件"))
        ]
        rows = []
        for subject in ("召回率", "准确率"):
            row = fact(subject, "material", subject + "80%", sid="s",
                       fields={"subject": subject, "quantity": "80%"})
            row["field_sources"] = {"quantity": row["source_refs"]}
            rows.append(row)
        page = reading_sections({"actions": actions, "materials": rows})
        self.assertEqual(page["actions"], actions)
        self.assertEqual(page["metrics"], rows)

    def test_conflicting_cancellation_cannot_leave_an_open_duplicate(self):
        row = fact("task", "action", "汇总结果", "assigned")
        cancelled = dict(row, id="other", status="cancelled")
        page = reading_sections({"actions": [row, cancelled]})
        self.assertFalse(page["actions"])
        self.assertIn(row, page["questions"])

    def test_topic_keeps_the_question_and_the_later_correction(self):
        proposal = fact("a", "discussion", "是否免去验收？", "proposed")
        changed = fact("b", "principle", "验收范围变了，仍须验收。",
                       fields={"reason": "验收范围变了"})
        confused = fact("c", "decision", "只讨论三点。")
        confused["source_refs"][0]["quote"] = "三点开会。"
        page = reading_payload({"discussion": [proposal], "principle": [changed],
                                "decisions": [confused]})
        self.assertFalse(page["decisions"])
        self.assertIn(changed, page["focus"])
        self.assertEqual({item["id"] for item in page["topics"][0]["items"]}, {"a","b","c"})

    def test_ambiguous_revocation_blocks_both_previous_assignments(self):
        a, b = [fact(i, "action", "提交附件", "assigned") for i in ("first","other")]
        unresolved = fact("end", "action", "取消前面的安排", "disputed",
                          linkage="unresolved", possible_predecessors=["first","other"])
        page = reading_sections({"actions":[a,b,unresolved]})
        self.assertEqual(page["actions"], [])
        self.assertTrue(page["questions"])

    def test_single_measurements_keep_distinct_scopes_and_normalize_spoken_percent(self):
        rows = []
        for scope in ("试运行", "小流量"):
            item = fact(scope, "material", "命中率百分之八十二点五", topic="命中率",
                        fields={"quantity":"百分之八十二点五", "scope":scope})
            item["field_sources"] = {"quantity": item["source_refs"]}
            rows.append(item)
        page = reading_payload({"materials": rows})
        self.assertEqual([r["cells"] for r in page["metrics"]],
                         [["命中率 · " + s, "—", "82.5%", "—"] for s in ("试运行", "小流量")])

    def test_owner_reading_follows_revision_and_never_replaces_detailed_or_member_views(self):
        from tests.test_minutes_service import MinutesServiceTests

        case = MinutesServiceTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.build()
        obj = case.get("/minutes?section=focus")
        task, = obj["reading"]["actions"]
        self.assertEqual(task["text"], "交方案")
        self.assertNotIn("reading", case.get("/minutes?section=actions"))
        member = case.client.get(case.base + "/minutes?section=focus", headers=case.mh)
        self.assertNotIn("reading", member.json)
        for field, value in (("team", "测试组"), ("team", ""), ("lead", "值班组"), ("status", "done")):
            result = case.client.post(case.base + "/minutes/events", headers=case.h, json={
                "action": "confirm", "key": field + str(obj["revision"]), "expected_revision": obj["revision"],
                "fact_id": task["id"], "field": field, "value": value,
            })
            self.assertEqual(result.status_code, 200, result.data)
            obj = case.get("/minutes?section=focus")
        item, = obj["reading"]["actions"]
        self.assertNotIn("team", item["roles"])
        self.assertEqual(item["roles"]["lead"], "值班组")
        self.assertEqual(item["status"], "done")
        self.assertFalse(task_eligible(item))

    def test_uncertainty_and_inactive_work_do_not_become_tasks(self):
        proposal = fact("p", "decision", "不需要巡检了吗？", "disputed")
        tasks = [fact(str(i), "action", "整理巡检样本", state,
                      fields={"deliverable": "整理巡检样本"})
                 for i, state in enumerate(["cancelled", "superseded", "proposed",
                                           "conditional", "done", "disputed", "stated"])]
        sections = dict(focus=[proposal], overview=[proposal], decisions=[proposal],
                        actions=tasks, personal=[{"text": "仅自己可见"}])
        before = deepcopy(sections)
        reading = reading_sections(sections)
        self.assertFalse(reading["decisions"])
        self.assertEqual([a["status"] for a in reading["actions"]], ["done"])
        self.assertFalse(any(task_eligible(a) for a in tasks))
        self.assertEqual(sections, before)
        doc = render(dict(title="合成巡检", revision=1, sections=sections, transcript_gaps=True))
        self.assertNotIn("仅自己可见", doc)
        self.assertIn("缺口", doc)
        self.assertIn("待核实", doc)
        self.assertNotIn("暂无可核实内容", doc)
        self.assertNotIn("## 明确决定", doc)

    def test_ambiguous_owner_and_task_identity(self):
        a = fact("a", "action", "导出样本", "assigned", fields={"deliverable": "导出样本"})
        duplicate = dict(a, id="b", status="disputed")
        other = fact("d", "action", "导出样本", "accepted", roles={"lead":"乙组"},
                     fields={"deliverable": "导出样本", "scope": "次季"})
        rv = reading_sections({"actions": [a, duplicate, other]})
        self.assertIn(other, rv["actions"])
        self.assertFalse(any(x["id"] in ("a", "b") for x in rv["actions"]))
        self.assertTrue(rv["questions"])
        self.assertFalse(task_eligible(dict(a, basis_stale=True)))
        self.assertFalse(task_eligible(dict(a, variants={"due": [{"value":"周三"}]})))
        self.assertFalse(task_eligible(dict(a, status="conditional")))
        self.assertFalse(task_eligible(dict(a, text="好，行。",fields={})))
        self.assertFalse(task_eligible(dict(a, text="投一下屏",fields={})))
        self.assertFalse(task_eligible(dict(a, text="无需提交了吗？",fields={})))

    def test_comparisons_in_spoken_chinese_and_business_units(self):
        for text, label, old, new, expected in (
            ("预算不变，专项预算从120万元压降到80万元", "预算", "120万元", "80万元", "−40万元"),
            ("周期由4周缩短到2周", "周期", "4周", "2周", "−2周"),
            ("良率从百分之八十提升到百分之九十五", "良率", "百分之八十", "百分之九十五", "+15 个百分点"),
            ("样机由三台增加到五台", "样机", "三台", "五台", "+2台"),
        ):
            item = fact("f", "material", text, fields={"subject": label, "prior": old, "quantity": new})
            item["field_sources"] = {k: item["source_refs"] for k in item["fields"]}
            row, = reading_payload({"materials": [item]})["metrics"]
            self.assertEqual(row["cells"][-1], expected)

    def test_evidence_backed_comparisons_only(self):
        metric = fact("a", "material", "首屏耗时从320毫秒降到180毫秒。",
                      fields={"subject":"首屏耗时","prior":"320毫秒","quantity":"180毫秒"})
        metric["field_sources"] = {k: metric["source_refs"] for k in metric["fields"]}
        bad = dict(metric, id="b", text="两个口径", fields={**metric["fields"],"prior":"320秒"})
        sections = {"materials":[metric, bad]}
        data = reading_payload(sections)
        self.assertEqual([m["cells"] for m in data["metrics"]],
                         [["首屏耗时", "320毫秒", "180毫秒", "−140毫秒"]])
        self.assertIn("320毫秒",render(dict(title="演示",revision=1,sections=sections)))
        self.assertFalse(reading_payload({"materials":[dict(metric, basis_stale=True)]})["metrics"])
