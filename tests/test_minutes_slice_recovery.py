"""Synthetic, offline regressions for bounded recovery of minutes evidence."""

import json
import tempfile
import threading
from collections import Counter
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from live.failure_diagnostics import RequestOutcomeUnknown
from live.minutes_budget import BudgetPause
from live.minutes_pipeline import FIELD_WINDOWS, IncompleteSlice, generate, permitted_role
from live.minutes_service import page_callbacks
from live.model_budget import ModelBudgetExhausted
from live.model_stream import CompletionLimit
from live.model_transport import ModelHTTPError
from live.output_validation import OutputValidationError
from live.store import LiveError
from live.workbench_contracts import NewMeeting, Utterance
from live.workbench_runtime import TextModel
from tests.workbench_search_fixture import create_app


TEXT = "由王甲负责，周五交样片。由王甲负责，但这项安排已撤回。由李乙负责，交复核稿。"


def page(*claims, **changes):
    return {"coverage": [1], "claims": list(claims), **changes}


def assignment(ref, value="王甲"):
    return {
        "kind": "action",
        "topic": "责任分工",
        "text": f"由{value}负责",
        "refs": [ref],
        "fields": [{"field": "assigned", "value": value, "refs": [ref]}],
    }


def audit(candidate, *, state="assigned", evidence=None):
    return {
        "verdicts": [
            {
                "candidate": candidate["candidate"],
                "disposition": "retain",
                "supported_fields": ["assigned"],
                "supported_text": candidate["text"],
                "verified_state": state,
                "evidence": candidate["refs"] if evidence is None else evidence,
            }
        ]
    }


class MinutesSliceRecoveryTests(TestCase):
    def test_unique_typography_is_restored_before_checkpoint_and_review(self):
        self.work["segments"][0]["text"] = "前言。由王甲负责，  周五交样片。"
        sent = []

        def reply(system, data, **kwargs):
            sent.append(data)
            if "candidates" in data:
                candidate, = data["candidates"]
                self.assertEqual(candidate["refs"][0]["quote"], "由王甲负责，  周五交样片")
                return audit(candidate)
            return page(assignment({"span": 1, "quote": "由王甲负责,周五交样片"}))

        result = self.run_model(reply)
        self.assertEqual(3, len(sent))
        ref = result["facts"][0]["source_refs"][0]
        self.assertEqual("由王甲负责，  周五交样片", ref["quote"])
        self.assertEqual(ref["quote"], self.work["segments"][0]["text"][ref["start"]:ref["end"]])

    def test_format_repair_never_guesses_ambiguous_or_changed_evidence(self):
        from live.minutes_pipeline import Quote, bind, catalog
        self.work["segments"][0]["text"] = "甲，周五。甲， 周五。金额为1 000元。乙，不提交。"
        source = catalog(self.work["segments"])
        for value in ("甲,周五", "金额为1000元", "乙,提交", "乙。不提交"):
            with self.subTest(value=value), self.assertRaises(OutputValidationError):
                bind(Quote(span=1, quote=value), source, {1})
        with self.assertRaises(OutputValidationError):
            bind(Quote(span=1, quote="乙,不提交", occurrence=2), source, {1})

    def test_parallel_continuations_share_a_single_scan_ceiling(self):
        self.work["segments"] = [
            {"id": f"s{i}", "revision": 1, "text": "合成。" * 300} for i in range(12)
        ]
        self.work["max_workers"] = 6
        calls = []
        def reply(system, data, **kwargs):
            calls.append(data["pass"])
            return page(coverage=[], more=True, continuation=data["continuation"] + "a")

        with self.assertRaises(LiveError) as caught:
            self.run_model(reply)
        self.assertEqual("minutes_scan_limit", caught.exception.details["code"])
        self.assertEqual(["extract"] * 24, calls)

    def test_persistent_multi_span_rejections_stop_before_single_sentence_fanout(self):
        self.work["segments"] = [
            {"id": f"s{i}", "revision": 1, "text": "合成记录，待复核。" * 4}
            for i in range(507)
        ]
        calls = []

        def reply(system, data, **kwargs):
            ids = [s["span"] for s in data["segments"]]
            calls.append(len(ids))
            return page(coverage=ids if len(ids) <= 3 else [])

        with self.assertRaises(IncompleteSlice):
            self.run_model(reply)
        self.assertLessEqual(len(calls), 16)

    def setUp(self):
        self.work = {
            "meeting": {"id": "synthetic", "title": "合成试验"},
            "segments": [{"id": "s1", "revision": 1, "text": TEXT}],
            "minutes_v2_requested": True,
            "max_workers": 1,
        }
        self.model = TextModel(None, config=object())
        self.addCleanup(self.model.close)

    def run_model(self, reply):
        with patch.object(self.model, "call", side_effect=reply):
            return self.model.summarize(self.work)

    def test_failed_leaf_retries_without_resending_parent_or_completed_sibling(self):
        saved = {}
        self.work.update(segments=[{"id": str(i), "revision": 1, "text": "发言"} for i in range(32)],
                         load_page=lambda phase, index: saved.get((phase, index)),
                         save_page=lambda phase, index, value: saved.update({(phase, index): value}))
        seen = []
        def reject(system, data, **kwargs):
            ids = [row["span"] for row in data["segments"]]
            seen.append(ids)
            return page(coverage=[] if 10 in ids else ids)
        for _ in range(2):
            seen.clear()
            with self.assertRaises(IncompleteSlice):
                self.run_model(reject)
        self.assertEqual([list(range(9, 17))] * 2, seen)

    def test_reading_resumes_only_unfinished_segments_and_does_not_send_saved_prose(self):
        saved = {}
        self.work.update(draft_only=True, segments=[{"text": "周五交初稿。"}, {"text": "甲" * 18000},
                                                  {"text": "乙" * 18000}, {"text": "前面那个改下周一。"}],
                         load_page=lambda phase, index: saved.get((phase, index)),
                         save_page=lambda phase, index, value: saved.update({(phase, index): value}))
        saved["reading-v1", 1] = {"markdown": "旧版分段草稿，禁止发出"}
        calls = []
        def reply(_system, data, **kwargs):
            self.assertNotIn("旧版分段草稿", str(data))
            calls.append(self.model._usage_local.stage)
            if len(calls) == 3:
                raise RequestOutcomeUnknown()
            if "items" in data:
                self.assertIn("周五交初稿", str(data))
                self.assertIn("前面那个改下周一", str(data))
                return {"overview": "初稿改期。", "revisions": [
                    {"item": 1, "basis": len(data["items"]), "replacement": "改到下周一交初稿。"}]}
            if len(calls) > 3:
                self.assertNotIn("周五交初稿", data["transcript"])
            if "topics" in data:
                return {"checked": [1], "gaps": []}
            lines = data["transcript"].splitlines()
            line = lines[-1] if "前面那个" in lines[-1] else lines[0]
            n, text = line.split(" ", 1)
            return {"topics": [{"title": f"安排{n}", "body": text + n, "evidence_ids": [int(n)]}]}
        with self.assertRaises(RequestOutcomeUnknown):
            self.run_model(reply)
        result = self.run_model(reply)
        self.assertEqual(2 * result["parts"] + 2, len(calls))
        self.assertIn("改到下周一交初稿。", result["draft"])
        self.assertNotIn("周五交初稿", result["draft"])
        self.assertNotIn("facts", result)

    def test_truncated_short_draft_tries_structured_recovery_without_abbreviation(self):
        self.work.update(draft_only=True, on_response=lambda: None, segments=[{"text": "讨论合成材料。"}])
        calls = []
        def reply(_system, data, **kwargs):
            calls.append(data)
            kwargs["on_response"]()
            raise OutputValidationError([{"field": "response", "code": "output_token_limit"}],
                                        terminal=True, response={"finish_reason": "length"})
        with self.assertRaises(OutputValidationError):
            self.run_model(reply)
        self.assertEqual(3, len(calls))
        self.assertNotIn("400", calls[1]["correction_instruction"])
        self.assertIn("1 ", calls[2]["transcript"])

    def test_numbered_repair_binds_the_chosen_occurrence_before_independent_audit(self):
        narrow, seen = [], []

        def reply(system, data, **kwargs):
            seen.append((self.model._usage_local.stage, self.model._usage_local.correction))
            if "candidates" in data:
                candidate, = data["candidates"]
                ref, = candidate["fields"][0]["refs"]
                self.assertEqual(("由王甲负责", 2), (ref["quote"], ref["occurrence"]))
                return audit(candidate, state="cancelled")
            if data["pass"] == "review":
                return page()
            if "field_window" not in data:
                return page(coverage=[])
            keys = data["field_window"]
            if "assigned" not in keys:
                return page()
            if "excerpts" not in data:
                if "validation_feedback" not in data:
                    return page(assignment({"span": 1, "quote": "与原话不符"}))
                self.assertEqual("quote_mismatch", data["validation_feedback"][0]["code"])
                return page(assignment({"span": 1, "quote": "由李乙负责"}))
            narrow.append(data)
            excerpts = data["excerpts"]
            second = next(e for e in excerpts if e["text"] == "由王甲负责" and e["occurrence"] == 2)
            self.assertEqual(TEXT.index("由王甲负责", 1), second["start_in_span"])
            self.assertIn("由王甲负责，但这项安排已撤回。", {e["text"] for e in excerpts})
            if len(narrow) == 1:
                other = next(e for e in excerpts if e["text"] == "由李乙负责")
                return page(assignment({"excerpt_id": other["excerpt_id"]}))
            self.assertEqual("field_value_mismatch", data["validation_feedback"][0]["code"])
            self.assertIn("assigned", data["correction_instruction"])
            return page(assignment({"excerpt_id": second["excerpt_id"]}))

        result = self.run_model(reply)
        self.assertEqual(2, len(narrow))
        self.assertEqual([("summary_extract", True)] * 3, [r for r in seen if r[1]])
        self.assertEqual(11, result["coverage"]["requests"])
        self.assertEqual({"summary_extract": 9, "summary_review": 2}, Counter(stage for stage, _ in seen))
        fact, = result["facts"]
        self.assertEqual({}, fact["roles"])
        self.assertEqual(TEXT.index("由王甲负责", 1), fact["source_refs"][0]["start"])

    def test_full_sentence_distinguishes_retraction_from_unrelated_negation(self):
        for suffix, expected in (
            ("改由李乙负责。", False),
            ("如果李乙缺席就通知我。", True),
            ("王甲不再负责，改由李乙负责。", False),
            ("不对，改由李乙负责。", False),
            ("后来确认不是由王甲负责。", False),
            ("如果样片通过。", False),
            ("李乙不负责。", True),
            ("王甲不再协助。", True),
            ("数据不对就重算。", True),
        ):
            ref = {"quote": "由王甲负责", "role_context": "由王甲负责，" + suffix,
                   "relation": "direct", "disputed": False}
            with self.subTest(suffix=suffix):
                self.assertEqual(expected, permitted_role("assigned", "王甲", [ref]))

    def test_role_is_checked_at_the_selected_occurrence_not_anywhere_in_the_sentence(self):
        for text, occurrence, expected in (
            ("不是由王甲负责，最终由王甲负责。", 1, {}),
            ("不是由王甲负责，最终由王甲负责。", 2, {"assigned": "王甲"}),
            ("谁来跟进？由王甲负责。", 1, {"assigned": "王甲"}),
            ("由王甲负责，改由李乙负责。", 1, {}),
        ):
            self.work["segments"][0]["text"] = text
            def reply(system, data, **kwargs):
                if "candidates" in data:
                    return audit(data["candidates"][0])
                return page(assignment({"span": 1, "quote": "由王甲负责", "occurrence": occurrence}))
            with self.subTest(text=text, occurrence=occurrence):
                result = self.run_model(reply)
                self.assertEqual(result["facts"][0]["roles"], expected)

    def test_numbered_action_does_not_pair_another_persons_task_with_a_role(self):
        self.work["segments"][0]["text"] = "由王甲负责样片。由李乙负责复核稿。"
        errors = []
        def reply(system, data, **kwargs):
            if "candidates" in data:
                return audit(data["candidates"][0], evidence=[{"span": 1, "quote": "由李乙负责复核稿。"}])
            if data["pass"] == "review":
                return page()
            if "field_window" not in data:
                return page(coverage=[])
            if "assigned" not in data["field_window"]:
                return page()
            if "excerpts" not in data:
                return page(coverage=[])
            claim = assignment({"excerpt_id": 2}, "李乙")
            if "validation_feedback" not in data:
                claim["refs"] = [{"excerpt_id": 1}]
            else:
                errors.extend(issue["code"] for issue in data["validation_feedback"])
            return page(claim)
        result = self.run_model(reply)
        fact, = result["facts"]
        self.assertEqual(fact["text"], "由李乙负责复核稿。")
        self.assertEqual(fact["roles"], {"assigned": "李乙"})
        self.assertEqual(errors, ["excerpt_claim_mismatch"])

    def test_narrow_invalid_reference_or_incomplete_page_never_becomes_coverage(self):
        for bad, code in (
            (page(assignment({"excerpt_id": 900})), "excerpt_out_of_range"),
            (page(coverage=[]), "coverage_mismatch"),
            (page(more=True, continuation="private-marker"), "continuation_stalled"),
        ):
            calls = []

            def reply(system, data, **kwargs):
                if "excerpts" in data:
                    calls.append(data)
                    return bad
                if "field_window" not in data or "assigned" in data["field_window"]:
                    return page(coverage=[])
                return page()

            with self.subTest(code=code):
                with self.assertRaises(IncompleteSlice) as caught:
                    self.run_model(reply)
                error = caught.exception
                self.assertEqual(2, len(calls))
                self.assertEqual(("extract", [1], 2, code, 1),
                                 (error.phase, error.spans, error.group_ix, error.error_code, error.corrections))
                self.assertNotIn("private-marker", json.dumps(vars(error)))

    def test_continuation_failure_does_not_restart_as_a_numbered_selection(self):
        for grouped in (False, True):
            calls = []

            def reply(system, data, **kwargs):
                calls.append(data)
                if grouped and "field_window" not in data:
                    raise CompletionLimit("bytes", 100)
                return page(more=True, continuation="cursor")

            with self.subTest(grouped=grouped):
                with self.assertRaises(IncompleteSlice) as caught:
                    self.run_model(reply)
                error = caught.exception
                self.assertEqual("continuation_stalled", error.error_code)
                self.assertEqual(0 if grouped else None, error.group_ix)
                self.assertEqual(4 if grouped else 3, len(calls))
                self.assertFalse(any("excerpts" in p for p in calls))
                self.assertIn("continuation", calls[-1]["correction_instruction"])

    def test_dispatch_and_authorization_failures_never_trigger_narrow_selection(self):
        for error in (
            RequestOutcomeUnknown(), BudgetPause("暂停"), ModelBudgetExhausted(),
            ModelHTTPError(429), LiveError("权限已变化", 409), TimeoutError(), ValueError("not a response"),
            OutputValidationError([{"code": "unrelated_terminal_error"}], terminal=True),
        ):
            calls = []

            def structured(system, data, contract, validate, **kwargs):
                calls.append(data)
                if "field_window" not in data:
                    raise CompletionLimit("bytes", 100)
                raise error

            with self.subTest(error=type(error).__name__):
                with self.assertRaises(type(error)) as caught:
                    generate(structured, self.work)
                self.assertIs(error, caught.exception)
                self.assertEqual(2, len(calls))

    def test_cancel_after_last_rejected_field_page_blocks_numbered_request(self):
        cancelled = self.work["cancel_event"] = threading.Event()
        calls = []

        def reply(system, data, **kwargs):
            calls.append(data)
            if "field_window" not in data:
                raise CompletionLimit("bytes", 100)
            if "validation_feedback" in data:
                cancelled.set()
            return page(coverage=[])

        with self.assertRaises(LiveError):
            self.run_model(reply)
        self.assertEqual(3, len(calls))
        self.assertFalse(any("excerpts" in data for data in calls))

    def test_field_outside_group_is_rejected_in_both_formats(self):
        rejected = []

        def reply(system, data, **kwargs):
            if "field_window" not in data:
                raise CompletionLimit("bytes", 100)
            self.assertNotIn("assigned", data["field_window"])
            if "validation_feedback" in data:
                rejected.append(data["validation_feedback"][0]["code"])
            ref = {"excerpt_id": 1} if "excerpts" in data else {"span": 1, "quote": "由王甲负责"}
            return page(assignment(ref))

        with self.assertRaises(IncompleteSlice) as caught:
            self.run_model(reply)
        self.assertEqual(["field_out_of_window"] * 2, rejected)
        self.assertEqual("field_out_of_window", caught.exception.error_code)
        self.assertEqual(0, caught.exception.group_ix)

    def test_recovered_claim_keeps_global_offsets_on_a_split_utterance(self):
        text = self.work["segments"][0]["text"] = "甲" * 1099 + "。" + TEXT

        def reply(system, data, **kwargs):
            if "candidates" in data:
                candidate, = data["candidates"]
                return audit(candidate)
            spans = [s["span"] for s in data["segments"]]
            if data["pass"] == "review" or 2 not in spans:
                return page(coverage=spans)
            if "field_window" not in data:
                raise CompletionLimit("bytes", 100)
            if "assigned" not in data["field_window"]:
                return page(coverage=spans)
            if "excerpts" not in data:
                return page(coverage=[])
            selected = next(e for e in data["excerpts"] if e["text"] == "由李乙负责")
            ref = {"excerpt_id": selected["excerpt_id"], "relation": "qualified"}
            return page(assignment(ref, "李乙"), coverage=spans)

        result = self.run_model(reply)
        self.assertEqual([2, 2, 2], [result["coverage"][k] for k in ("extract", "review", "expected")])
        fact, = result["facts"]
        self.assertEqual({"assigned": "李乙"}, fact["roles"])
        ref, = fact["field_sources"]["assigned"]
        self.assertEqual("qualified", ref["relation"])
        self.assertEqual(text.index("由李乙负责"), ref["start"])
        self.assertEqual("由李乙负责", text[ref["start"]:ref["end"]])

    def test_audit_rejection_has_bounded_candidate_and_quote_feedback(self):
        audits = []

        def reply(system, data, **kwargs):
            if "candidates" not in data:
                return page(assignment({"span": 1, "quote": "由李乙负责"}, "李乙"))
            audits.append(data)
            if len(audits) == 1:
                return {"verdicts": []}
            return audit(data["candidates"][0], evidence=[{"span": 2, "quote": "不应进入诊断"}])

        with self.assertRaises(IncompleteSlice) as caught:
            self.run_model(reply)
        self.assertEqual(2, len(audits))
        self.assertIn("candidate", audits[1]["correction_instruction"])
        self.assertIn("span", audits[1]["correction_instruction"])
        self.assertEqual("audit_candidates_mismatch", audits[1]["validation_feedback"][0]["code"])
        error = caught.exception
        self.assertEqual(("audit", "span_out_of_range", 1), (error.phase, error.error_code, error.corrections))
        self.assertNotIn("不应进入诊断", json.dumps(vars(error), ensure_ascii=False))

    def test_field_schema_and_saved_partial_work_are_scoped_to_the_same_version(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        app = create_app(root / "state.sqlite3", {
            "TESTING": True, "WORKBENCH_ROOT": root / "meetings",
            "WORKBENCH_CAPABILITIES": {"model_enabled": True, "minutes_v2": True},
        })
        wb = app.extensions["workbench"]
        self.addCleanup(wb.store.close)
        owner, _, _, agent = [wb.store.authenticate(m["token"]) for m in wb.store.seed(fixture=True)["members"]]
        mid = wb.create(owner, NewMeeting(title="合成", data_scope="synthetic"))["id"]
        wb.utterance(owner, mid, Utterance(text=TEXT, segment_id="s1"))
        wb.control(owner, mid, "end")
        work = wb.summary_work(agent)
        work.update(page_callbacks(wb, agent, work))
        with patch("live.minutes_pipeline.PROMPT_VERSION", "minutes-evidence-v2.4"):
            old_pages = page_callbacks(wb, agent, work)
            old_pages["save_page"]("extract:1", 1, [])
        called = []

        def structured(system, data, contract, validate, **kwargs):
            if "candidates" in data:
                candidate, = data["candidates"]
                verdicts = audit(candidate)
                verdicts["verdicts"][0]["supported_fields"] = ["assigned", "subject", "deliverable"]
                return validate(contract.model_validate(verdicts))
            if data["pass"] == "review":
                return validate(contract.model_validate(page()))
            if "field_window" not in data:
                raise CompletionLimit("bytes", 100)
            window = data["field_window"]
            called.append(window)
            schema = contract.model_json_schema()
            enums = [d["properties"]["field"]["enum"] for d in schema["$defs"].values()
                     if "field" in d.get("properties", {})]
            self.assertEqual([list(window)], enums)
            # Each field window sees only one part of this supported action.
            ref = {"span": 1, "quote": "由李乙负责"}
            for key, value, evidence in (("subject", "李乙", ref),
                                         ("deliverable", "复核稿", {"span": 1, "quote": "交复核稿"})):
                if key in window:
                    claim = assignment(ref, "李乙")
                    claim["fields"] = [{"field": key, "value": value, "refs": [evidence]}]
                    return validate(contract.model_validate(page(claim)))
            if "assigned" in window:
                if "excerpts" not in data:
                    raise CompletionLimit("bytes", 100)
                if len(called) == 4:
                    raise OutputValidationError([{"code": "private-marker"}], corrections=1)
                selected = next(e for e in data["excerpts"] if e["text"] == "由李乙负责")
                claim = assignment({"excerpt_id": selected["excerpt_id"]}, "李乙")
                return validate(contract.model_validate(page(claim)))
            return validate(contract.model_validate(page()))

        with self.assertRaises(IncompleteSlice) as caught:
            generate(structured, work)
        self.assertEqual("invalid_output", caught.exception.error_code)
        self.assertNotIn("private-marker", str(caught.exception))
        self.assertEqual("复核稿", work["load_page"]("extract:fields:1", 1)[0]["fields"][0]["value"])
        self.assertIsNone(work["load_page"]("extract:1", 1))
        self.assertEqual([], old_pages["load_page"]("extract:1", 1))
        with wb.store.read_transaction(fenced=True) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM wb_minutes_head WHERE mid=?", (mid,)).fetchone())
        result = generate(structured, work)
        self.assertEqual([0, 1, 2, 2, 2, 2, 3], [FIELD_WINDOWS.index(keys) for keys in called])
        wb.finish_summary(agent, work, result)
        with wb.store.read_transaction(fenced=True) as db:
            coverage = json.loads(db.execute("SELECT coverage FROM wb_minutes_run WHERE mid=?", (mid,)).fetchone()[0])
            saved = json.loads(db.execute("SELECT data FROM wb_minutes_fact WHERE mid=?", (mid,)).fetchone()[0])
        self.assertEqual([1, 1, 1], [coverage[k] for k in ("extract", "review", "expected")])
        self.assertEqual({"assigned": "李乙"}, saved["roles"])
        self.assertEqual({"deliverable": "复核稿", "subject": "李乙"}, saved["fields"])
        self.assertEqual("交复核稿", saved["field_sources"]["deliverable"][0]["quote"])
        self.assertEqual(TEXT.index("由李乙负责"), saved["field_sources"]["assigned"][0]["start"])
