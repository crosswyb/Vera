"""Perplexity's extract is evidence only within each literal, uninterrupted span."""
import hashlib
import unittest
from unittest.mock import patch

from live.original_evidence import official_source, target_for
from live.output_validation import OutputValidationError
from live.source_reader import quote_catalog, read_sources, select_relevant_quotes, validate_result


METHOD = "perplexity_search_returned_extract"


def record(text):
    return {"url": "https://fixture.invalid/note", "content": text, "read_method": METHOD}


def checked(source, quote):
    return validate_result({"answer": "合成证据测试", "claims": [
        {"text": "合成主张", "source_id": source["id"], "quote": quote}],
        "evidence_status": "supported", "uncertainty": [], "sources": [source]})


class PerplexitySourceSpans(unittest.TestCase):
    def test_ten_56_character_lines_remain_one_source_with_ten_distinct_quote_ids(self):
        rows = [f"条目{i:02}：" + chr(0x4E00 + i) * 51 for i in range(10)]
        self.assertEqual(set(map(len, rows)), {56})
        raw = "\n".join(rows)
        sources = read_sources([record(raw)])
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0]["text"], raw)
        self.assertEqual(sources[0]["content_hash"], hashlib.sha256(raw.encode()).hexdigest())
        choices = quote_catalog(sources)
        self.assertEqual([v["quote"] for v in choices], rows)
        self.assertEqual({v["source_id"] for v in choices}, {sources[0]["id"]})
        self.assertEqual(len({v["id"] for v in choices}), 10)
        for row in rows:
            self.assertEqual(checked(sources[0], row)["claims"][0]["quote"], row)

    def test_long_extract_keeps_tiny_tail_without_exceeding_quote_limit(self):
        for length in range(400, 409):
            raw = "字" * length
            src, = read_sources([record(raw)])
            choices = quote_catalog([src])
            self.assertTrue(all(8 <= len(x["quote"]) <= 400 for x in choices))
            self.assertEqual("".join(x["quote"] for x in choices), raw)

    def test_relevant_short_answer_is_reachable_without_longest_paragraph_winning(self):
        target = "Public fixture: viscosity threshold is 175."
        rows = ["Unrelated descriptive background sentence. " * 4] * 24
        rows.insert(17, target)
        src, = read_sources([record("\r\n".join(rows))])
        options = quote_catalog([src])
        shortlist = select_relevant_quotes({"title": "viscosity threshold 175"}, options, max_quotes=2)
        self.assertIn(target, [v["quote"] for v in shortlist])
        self.assertEqual(checked(src, target)["claims"][0]["quote"], target)

    def test_model_literal_quotes_may_not_cross_any_gap_in_source(self):
        left, right = "The left part is fictional. " * 5, "A separate right-hand excerpt. " * 4
        for gap in ("\n", "\r", "\r\n", "\u2028", "\u2029", " ... ", " […] ", "…"):
            with self.subTest(gap=repr(gap)):
                raw = left.strip() + gap + right.strip()
                # Caller-supplied and persisted source inventory must have the
                # same evidence boundary as the search adapter, without trusting
                # quote IDs or copied strings in generated model output.
                src = {"id": "source-1", "url": record(raw)["url"], "read_method": METHOD,
                       "read_status": "read", "text": raw, "title": "Fictional test source"}
                for joined in (left.strip()[-15:] + gap + right.strip()[:20],
                               left.strip()[-15:] + right.strip()[:20]):
                    with self.assertRaises(OutputValidationError):
                        checked(src, joined)
                for option in quote_catalog([src]):
                    self.assertTrue(option["quote"] in left or option["quote"] in right)
                self.assertEqual(official_source(target_for({"title": "GB/T 12345-2000 原文"}), src)[1], "unverified")

    def test_model_selects_short_span_and_cannot_repair_cross_gap_using_its_id(self):
        from live.provider_settings import ModelService
        from live.workbench_runtime import TextModel
        from tests.test_workbench_validation import ANSWER
        first = "Unrelated long synthetic paragraph on a different subject. " * 3
        last = "Fictional peak capacity is 172 units."
        src, = read_sources([record(first + "\n" + last)])
        model = TextModel(None, ModelService())
        self.addCleanup(model.close)
        def output(_system, content, **_kwargs):
            option = next(o for o in content["quote_options"] if o["quote"] == last)
            return {**ANSWER, "claims": [{"text": "Synthetic peak", "source_id": src["id"], "quote_id": option["id"]}]}
        with patch.object(model, "call", side_effect=output):
            result = model.answer({}, {"title": "peak capacity"}, [src])
        self.assertEqual(result["claims"][0]["quote"], last)
        def crossed(s, c, **kw):
            answer = output(s, c, **kw)
            answer["claims"][0]["quote"] = first.strip()[-18:] + "\n" + last
            return answer
        with patch.object(model, "call", side_effect=crossed) as call:
            with self.assertRaises(ValueError):
                model.answer({}, {"title": "peak capacity"}, [src])
            self.assertEqual(call.call_count, 2)  # Only the existing model correction, not another search.

    def test_metadata_and_page_length_do_not_qualify_uncitable_fragments(self):
        self.assertFalse(read_sources([record(("短句\n" * 150) + " ... " * 150)]))
        src, = read_sources([record(("短句\n" * 150) + " ... " * 150)], include_metadata=True)
        self.assertEqual((src["read_status"], src["text"]), ("metadata_only", ""))
