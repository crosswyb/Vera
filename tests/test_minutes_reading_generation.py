"""Synthetic checks for long minutes, corrections, and bounded recovery."""

from collections import Counter
from unittest import TestCase
from unittest.mock import Mock

from live.meeting_archive import MeetingArchive
from live.minutes_pipeline import (
    Claim, FieldClaim, Quote, Verdict, bind, catalog, generate, make_facts, threads,
)
from live.store import LiveError


def evidence(n):
    return [
        {"id": f"s{i}", "revision": 1, "text": f"合成主题{i}团队分工调整，资料汇总"}
        for i in range(n)
    ]


class ReadingGeneration(TestCase):
    def test_quantity_must_match_whole_number_even_in_shortened_evidence(self):
        for source, value in (("预算150万元", "50万元"), ("参会12人", "2人"),
                              ("耗时1.5秒", "5秒"), ("净增-12人", "12人"),
                              ("比例25%", "25"), ("预算一百五十万元", "五十万元")):
            c = catalog([dict(id="s", revision=1, text=source)])
            for excerpt in (value, source):
                with self.subTest(source=source, excerpt=excerpt):
                    q = Quote(span=1, quote=excerpt)
                    field = FieldClaim(field="quantity", value=value, refs=[q])
                    claim = Claim(kind="material", text=source, topic="预算", refs=[q], fields=[field])
                    verdict = Verdict(candidate=1, disposition="retain", supported_text=source,
                                      supported_fields=["quantity"], verified_state="stated", evidence=[q])
                    row, = make_facts([claim], [(verdict, {1})], c, "m")
                    self.assertNotIn("quantity", row["fields"])
                    self.assertEqual(row["text"], source)

    def test_relation_budget_scales_with_density_and_never_quadratically(self):
        from live.minutes_pipeline import _relation_allowance

        self.assertEqual(_relation_allowance(1, 28), 24)
        self.assertEqual(_relation_allowance(12, 120), 48)
        self.assertEqual(_relation_allowance(12, 380), 95)
        self.assertEqual(_relation_allowance(12, 10000), 120)

    def test_restatements_bounded_but_remote_correction_checks_all_predecessors(self):
        c = catalog(evidence(160))
        facts = [
            dict(id=f"f{i}", kind="discussion", topic=f"合成主题{i % 19}", text=c[i]["text"],
                 source_refs=[bind(Quote(span=i, quote=c[i]["text"]), c, {i})],
                 fields={}, roles={}, linkage="restatement" if i > 130 else "independent",
                 status="stated", mentions=1)
            for i in c
        ]
        facts[129]["linkage"] = "correction"
        calls = []
        checked = set()

        def model(label, instr, data, contract, validate):
            calls.append(data)
            edges = []
            span = data["new"]["raw_ids"][0]
            if span in (130, 140):
                for item in data["earlier"]:
                    s = item["raw_ids"][0]
                    if span == 130:
                        checked.add(s)
                    if (s in (1, 126) and span == 130) or (span == 140 and s == 7):
                        edges.append(dict(item=item["item"], relation="correction",
                                          proof=[dict(span=k, quote=c[k]["text"]) for k in (s, span)]))
            return validate(contract.model_validate({"edges": edges}))

        threads(facts, c, model)
        self.assertEqual(checked, set(range(1, 130)))
        self.assertEqual(facts[129]["possible_predecessors"], ["f1", "f126"])
        self.assertEqual(facts[129]["status"], "disputed")
        self.assertEqual(facts[139]["possible_predecessors"], ["f7"])
        self.assertEqual(facts[139]["linkage"], "unresolved")
        self.assertEqual(facts[6]["status"], "stated")
        self.assertLessEqual(len(calls), 40)

    def test_question_and_counterevidence_cannot_become_an_assignment(self):
        c = catalog([{"id": "a", "revision": 1, "text": "不用交样稿了，对吧？"},
                     {"id": "b", "revision": 1, "text": "仍然要交样稿。"}])
        question = Quote(span=1, quote="不用交样稿了")
        claim = Claim(kind="action", text=question.quote, topic="样稿", refs=[question])
        verdict = Verdict(candidate=1, disposition="retain", supported_text=claim.text,
                          supported_fields=[], verified_state="assigned",
                          evidence=[Quote(span=2, quote="仍然要交样稿。", relation="contradicts")])
        fact, = make_facts([claim], [(verdict, {1, 2})], c, "m")
        self.assertEqual(fact["status"], "disputed")

    def test_truncated_delivery_does_not_discard_waiver_or_question_in_context(self):
        c = catalog([{"id": str(i), "revision": 1, "text": s} for i, s in enumerate((
            "不用交样稿。", "你要交样稿，对吧？", "不用报销。由甲交样稿。",
            "旧稿不用了，由甲交样稿。", "乙交样稿，旧表暂缓。", "甲不用交样稿，乙先评审。",
            "请不要交样稿。", "禁止交样稿。", "甲已完成交样稿。", "如果验收通过，再交样稿。",
            "别再交样稿。", "不要交旧表，乙交样稿。",
        ))])
        for n in c:
            q = Quote(span=n, quote="交样稿")
            claim = Claim(kind="action", text=q.quote, topic="样稿", refs=[q])
            verdict = Verdict(candidate=1, disposition="retain", supported_text=q.quote,
                              supported_fields=[], verified_state="assigned", evidence=[q])
            fact, = make_facts([claim], [(verdict, {n})], c, "m")
            self.assertEqual(fact["status"], "assigned" if n in (3, 4, 5, 12) else "disputed", c[n]["text"])

    def test_resume_validated_reviews_and_continue_past_the_call_guard(self):
        saved, calls = {}, Counter()
        work = {
            "segments": evidence(1), "meeting": {"id": "m", "title": "合成"},
            "load_page": lambda *key: saved.get(key),
            "save_page": lambda phase, i, value: saved.__setitem__((phase, i), value),
        }
        ref = {"span": 1, "quote": "团队分工"}

        def model(system, data, contract, validate, **kwargs):
            calls[contract.__name__] += 1
            if "segments" in data:
                claims = [dict(kind="discussion", text="团队分工", topic=f"主题{i}", refs=[ref])
                          for i in range(310)]
                return validate(contract.model_validate(dict(coverage=[1], claims=claims)))
            return validate(contract.model_validate(dict(verdicts=[
                dict(candidate=row["candidate"], disposition="retain", verified_state="stated",
                     supported_fields=[], supported_text="团队分工", evidence=[ref])
                for row in data["candidates"]
            ])))

        with self.assertRaises(LiveError) as caught:
            generate(model, work, max_workers=1)
        self.assertEqual(caught.exception.details["code"], "minutes_scan_limit")
        self.assertLessEqual(calls["VerdictPage"], 24)
        result = generate(model, work, max_workers=1)
        self.assertEqual(len(result["facts"]), 310)
        self.assertEqual(calls["ScanPage"], 2)
        self.assertEqual(calls["VerdictPage"], 26)

    def test_failure_event_records_only_allowed_categories(self):
        archive = Mock()
        m = {"summary": {"generation": 2, "error": "model_contract_invalid",
                         "error_details": {"code": "minutes_incomplete_slice", "error_code": "quote_mismatch",
                                           "message": "fixture-private", "provider_code": "fixture-private",
                                           "phase": "audit", "request_id": 5}}}
        MeetingArchive._summary_event(archive, None, m, "failed")
        event = archive._event.call_args.args[-1]
        self.assertEqual(event["failure_code"], "minutes_incomplete_slice")
        self.assertEqual(event["failure_reason"], "quote_mismatch")
        self.assertEqual(event["failure_phase"], "audit")
        self.assertNotIn("fixture-private", str(event))
        self.assertNotIn("request_id", event)
        m["summary"]["error_details"]["code"] = "fixture-private"
        MeetingArchive._summary_event(archive, None, m, "failed")
        self.assertNotIn("fixture-private", str(archive._event.call_args.args[-1]))

    def test_cached_relations_resume_after_limit_without_double_dispatch(self):
        pages, checked = {}, []

        def model(system, data, contract, validate, **kwargs):
            if "segments" in data:
                ids = [s["span"] for s in data["segments"]]
                return validate(contract.model_validate(dict(coverage=ids, claims=[
                    dict(kind="discussion", text=f"分工{i}", topic=f"主题{i}",
                         linkage="restatement", refs=[dict(span=i, quote="团队分工")])
                    for i in ids
                ])))
            if "candidates" in data:
                return validate(contract.model_validate(dict(verdicts=[
                    dict(candidate=c["candidate"], disposition="retain", verified_state="stated",
                         supported_fields=[], supported_text=c["text"], evidence=c["refs"])
                    for c in data["candidates"]
                ])))
            checked.append(data["new"]["topic"])
            return validate(contract.model_validate({"edges": []}))

        work = {
            "meeting": {"id": "m", "title": "合成"}, "segments": evidence(28),
            "load_page": lambda *key: pages.get(key),
            "save_page": lambda phase, i, value: pages.__setitem__((phase, i), value),
        }
        with self.assertRaises(LiveError) as caught:
            generate(model, work, max_workers=1)
        self.assertEqual(caught.exception.details["code"], "minutes_scan_limit")
        self.assertEqual(len(checked), 24)
        result = generate(model, work, max_workers=1)
        self.assertEqual(result["coverage"]["requests"], 3)
        self.assertEqual(checked, [f"主题{i}" for i in range(2, 29)])
