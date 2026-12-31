"""Synthetic checks of the single-document writing path, including wire and lease guards."""

import json
import threading
from unittest import TestCase
from unittest.mock import patch

from live import minutes_budget, minutes_service
from live.failure_diagnostics import RequestOutcomeUnknown
from live.minutes_pipeline import READING_PASS, _StageCancelled, draft_estimate_stats, draft_input_limit
from live.output_validation import OutputValidationError
from live.provider_settings import ModelService
from live.store import LiveError
from live.workbench_contracts import MeetingPermissions, NewMeeting, Utterance
from live.workbench_runtime import TextModel
from tests import test_minutes_transport_recovery as transport


def synthetic_minutes(minutes):
    # Six 40-character utterances per minute, including punctuation.
    return [{"text": ("合成讨论" + "甲" * 35 + "。")} for _ in range(minutes * 6)]


def long_context_model():
    return ModelService(provider="openai_compatible", name="deepseek-v4.1-flash",
                        base_url="https://opencode.ai/zen/go/v1", thinking="disabled")


def numbered(data):
    pairs = (line.split(" ", 1) for line in data["transcript"].splitlines())
    return {int(n): text for n, text in pairs}


def topic(lines, body=None):
    first = next(iter(lines))
    return {"topics": [{"title": f"材料{first}", "body": body or f"材料{first}需要复查。",
                        "evidence_ids": [first]}]}


def fixture_reply(data):
    if "items" in data:
        return {"overview": "各组复查材料。", "revisions": []}
    if "topics" in data:
        return {"checked": [1], "gaps": []}
    return topic(numbered(data))


class DocumentWritingTests(TestCase):
    def test_long_review_never_accepts_an_overview_alone(self):
        self.model.config = long_context_model()
        self.work["segments"] = [{"text": f"第{i % 10 + 1}项方案，核对第{i}号仓的库存与提货记录。"}
                                 for i in range(2200)]
        def answer(stage, system, data):
            self.assertNotIn("400 字", str(data))
            return {"markdown": "## 会议概述\n讨论了多项议题。"}
        with self.assertRaises(OutputValidationError):
            self.write(answer)
        self.assertFalse(self.saved)

    def setUp(self):
        self.model = TextModel(None, config=object())
        self.addCleanup(self.model.close)
        self.saved = {}
        self.work = {
            "minutes_v2_requested": True, "draft_only": True,
            "segments": [{"text": "讨论两条路线，仍在比较。"}],
            "meeting": {"id": "synthetic", "title": "私密占位标题", "summary": {"result": "原稿占位"}},
            "preference_rules": [
                {"kind": "style", "key": "order", "value": "discussion_first"},
                {"kind": "style", "key": "format", "value": "paragraphs"},
                {"kind": "style", "key": "detail", "value": "detailed"},
                {"kind": "style", "key": "detail", "value": "私人写法占位"},
                {"kind": "alias", "key": "讨论", "value": "别名占位"},
            ],
            "owner_term_corrections": [{"confirmed_title": "私人术语占位"}],
            "follow_ups": [{"text": "私人跟进占位"}],
            "verified_references": ["私人查证占位"],
            "load_page": lambda *key: self.saved.get(key),
            "save_page": lambda phase, ix, value: self.saved.update({(phase, ix): value}),
        }

    def write(self, callback):
        def send(system, data, **kwargs):
            if kwargs.get("on_response"):
                kwargs["on_response"]()
            self.assertNotIn("占位", system + str(data))
            self.assertNotIn("previous_response", data)
            return callback(self.model._usage_local.stage, system, data)

        with patch.object(self.model, "call", side_effect=send):
            return self.model.summarize(self.work)

    def test_one_request_for_short_meeting_uses_only_fixed_writing_choices(self):
        calls = []

        def answer(stage, system, data):
            calls.append(stage)
            self.assertEqual(data, {"transcript": self.work["segments"][0]["text"]})
            for phrase in ("先简述讨论过程", "用短段落", "保留材料明确支持的条件",
                           "核心观点与工作原则", "重要讨论与取舍", "客户意向", "未决问题"):
                self.assertIn(phrase, system)
            return {"markdown": "仍在比较两条路线。", "facts": ["不应被保存"]}

        self.assertEqual({"draft": "仍在比较两条路线。", "parts": 1}, self.write(answer))
        self.assertEqual(["summary_overview"], calls)
        self.assertFalse(self.saved)

    def test_empty_headings_and_replies_requesting_input_are_not_minutes(self):
        for text in ("## 会议纪要\n很抱歉，无法整理本场会议。", "未提供原始转写，请补充后再试。",
                     "## 会议纪要", "## 会议纪要\n\n## 决定\n---\n- [ ]",
                     "## 概述\n- **请提供本次会议转写文本。**", "会议纪要\n===\n### 重要讨论"):
            with self.subTest(text=text):
                calls = []

                def answer(stage, system, data):
                    calls.append(stage)
                    return {"markdown": text}

                with self.assertRaises(OutputValidationError):
                    self.write(answer)
                self.assertEqual(["summary_overview"] * 2, calls)

        legitimate = ("## 客服话术\n讨论了“很抱歉，无法整理本场会议”的拒答提示。"
                      "未提供原始转写的工单由客服跟进。")
        self.assertEqual(legitimate, self.write(lambda *_: {"markdown": legitimate})["draft"])

    def test_cross_page_check_uses_all_source_and_resume_preserves_retractions(self):
        segments = synthetic_minutes(180)
        for i, text in {12: "甲组周五交样稿。", 85: "乙组周五交清单。", 630: "只在验收通过后提交。",
                        804: "甲组样稿的安排。", 805: "前面那个改下周一。", 806: "这次仅针对甲组。",
                        930: "乙每周任务是否也撤回？", 931: "乙的照旧。", 992: "不再交旧表。"}.items():
            segments[i]["text"] = text
        segments[992]["transcript_disputed"] = True
        self.work["segments"] = segments
        checked, final = [], []

        def answer(stage, system, data):
            if "items" in data:
                final.append(json.loads(json.dumps(data["items"])))
                if len(final) == 1:
                    raise RequestOutcomeUnknown()
                entries = data["items"]
                later = next(int(k) for k, v in entries.items() if "下周一" in v[1])
                return {"overview": "提交安排有调整。", "revisions": [
                    {"item": 1, "basis": later, "replacement": "甲组改到下周一交样稿，乙组仍在周五交清单。"}]}
            lines = numbered(data)
            if stage == "summary_review":
                checked.extend(lines.values())
                return {"checked": [1], "gaps": []}
            body = " ".join(v for v in lines.values() if "合成讨论" not in v)
            return topic(lines, body or None)

        with self.assertRaises(RequestOutcomeUnknown):
            self.write(answer)
        value = self.write(answer)["draft"]
        self.assertIn("甲组改到下周一", value)
        self.assertNotIn("甲组周五交样稿", value)
        self.assertEqual([("【有争议】" if s.get("transcript_disputed") else "") + s["text"]
                          for s in segments], checked)
        self.assertEqual(final[0], final[1])

    def test_keep_presentation_with_its_questions_when_page_nears_capacity(self):
        self.work["segments"] = ([{"text": "前一项讨论。"}] * 219 + [{"text": "接下来请下一组演示。"}]
                                 + [{"text": "说明设备。"}] * 20 + [{"text": "断网怎么办？"}, {"text": "可以暂存。"}])
        pages = []
        def answer(stage, system, data):
            if stage == "summary_extract":
                pages.append(list(numbered(data).values()))
            return fixture_reply(data)
        self.write(answer)
        self.assertEqual(pages[1][0], "接下来请下一组演示。")
        self.assertEqual(pages[1][-2:], ["断网怎么办？", "可以暂存。"])
        self.assertEqual(sum(pages, []), [s["text"] for s in self.work["segments"]])

    def test_repair_backwards_revision_without_rewriting_checked_pages(self):
        self.work["segments"] = [{"text": "首批设备周一交付。"}, {"text": "更正为周四交付。"}]
        stages = []
        def answer(stage, system, data):
            stages.append(stage)
            if "items" in data:
                fixed = "validation_feedback" in data
                return {"overview": "交付改期。", "revisions": [
                    {"item": 1 if fixed else 2, "basis": 2 if fixed else 1,
                     "replacement": "首批设备改为周四交付。" if fixed else "错误改动。"}]}
            if "topics" in data:
                return {"checked": [1, 2], "gaps": []}
            return {"topics": [{"title": "交付", "body": text, "evidence_ids": [i]}
                               for i, text in numbered(data).items()]}
        text = self.write(answer)["draft"]
        self.assertIn("首批设备改为周四交付", text)
        self.assertNotIn("周一", text)
        self.assertNotIn("错误改动", text)
        self.assertEqual(stages, ["summary_extract", "summary_review", "summary_review", "summary_review"])

    def test_ignore_verbatim_echoes_even_when_last_item_cites_itself(self):
        self.work["segments"] = [{"text": "周一交付。"}, {"text": "改为周四。"}]
        def answer(stage, system, data):
            if "items" in data:
                self.assertNotIn("validation_feedback", data)
                return {"overview": "交付改期。", "revisions": [
                    {"item": 1, "basis": 2, "replacement": "周四交付。"},
                    {"item": 2, "basis": 2, "replacement": "改为周四。"}]}
            if "topics" in data:
                return {"checked": [1, 2], "gaps": []}
            return {"topics": [{"title": "交付", "body": text, "evidence_ids": [i]}
                               for i, text in numbered(data).items()]}
        text = self.write(answer)["draft"]
        self.assertIn("周四交付。", text)
        self.assertNotIn("周一", text)

    def test_short_truncated_composition_strictly_shrinks_and_keeps_later_change(self):
        self.work["segments"] = [{"text": "交付周一开始。"}, {"text": "改为周四。"}]
        groups = []
        def answer(stage, system, data):
            if "items" in data:
                keys = list(data["items"])
                groups.append(keys)
                if len(keys) == 2:
                    raise OutputValidationError([], terminal=True, response={"finish_reason": "length"})
                if "2" in keys:
                    return {"overview": "交付改期。", "earlier_context": "周四开始。", "revisions": []}
                return {"overview": "周四开始。", "revisions": [
                    {"item": 1, "basis": data["later"]["basis"], "replacement": "周四开始交付。"}]}
            if "overviews" in data:
                return {"markdown": "本次更新交付时间。"}
            if "topics" in data:
                return {"checked": [1, 2], "gaps": []}
            return {"topics": [{"title": "交付", "body": text, "evidence_ids": [i]}
                               for i, text in numbered(data).items()]}
        text = self.write(answer)["draft"]
        self.assertEqual(groups, [["1", "2"], ["2"], ["1"]])
        self.assertIn("周四开始交付", text)
        self.assertNotIn("周一", text)

    def test_ten_topics_repair_missing_middle_and_keep_last_correction(self):
        self.work["segments"] = [{"text": f"方案{i}，核实货架第{j}号的安全距离和成本。"}
                                 for i in range(10) for j in range(220)]
        self.work["segments"][-1]["text"] = "方案0的周二上线安排撤回，改到周四。"
        retries = []
        def answer(stage, system, data):
            if "items" in data:
                items = data["items"]
                self.assertIn("撤回", str(items))
                return {"overview": "十项方案完成评审。", "revisions": [
                    {"item": 1, "basis": len(items), "replacement": "方案0改在周四试点，周二安排已撤回。"}]}
            lines = numbered(data)
            if stage == "summary_review":
                missing = any("方案5，" in v for v in lines.values()) and "方案5" not in str(data["topics"])
                return {"checked": list(range(1, 1 + len(data["topics"]))), "gaps": ["漏了方案5"] if missing else []}
            if "gaps" in data:
                retries.append(data["gaps"])
            topics = []
            for i in range(10):
                ids = [k for k, v in lines.items() if v.startswith(f"方案{i}")]
                if ids and (i != 5 or "gaps" in data):
                    topics.append({"title": f"方案{i}", "body": lines[ids[0]], "evidence_ids": ids[:1]})
            return {"topics": topics}
        result = self.write(answer)["draft"]
        self.assertTrue(retries)
        for i in range(10):
            self.assertEqual(result.count(f"## 方案{i}\n"), 1)
        self.assertIn("周四试点", result)

    def test_dense_changes_carry_final_decision_back_to_first_topic_with_bounded_requests(self):
        self.work["segments"] = [{"text": f"仓库{i}更正交付要求，原时间撤回，调整到下周复查。"}
                                 for i in range(2200)]
        self.work["segments"][-1]["text"] = "第一项取消周五交付，改到下周四。"
        requests = []
        def answer(stage, system, data):
            requests.append(stage)
            self.assertLess(len(json.dumps(data, ensure_ascii=False).encode()), 64000)
            if "overviews" in data:
                return {"markdown": "按修订后的计划执行。"}
            if "items" in data:
                self.assertIn("下周四", str(data))
                if "1" in data["items"]:
                    return {"overview": "交付改期。", "revisions": [
                        {"item": 1, "basis": data["later"]["basis"], "replacement": "第一项改到下周四。"}]}
                return {"overview": "批次逐一复查。", "revisions": [], "earlier_context": "第一项改到下周四。"}
            if "topics" in data:
                return {"checked": [1], "gaps": []}
            lines = numbered(data)
            return topic(lines, "周五交付。" if 1 in lines else f"批次{min(lines)}。" + "材料明细。" * 320)
        result = self.write(answer)
        self.assertIn("第一项改到下周四。", result["draft"])
        self.assertNotIn("周五交付。", result["draft"])
        self.assertGreater(len(result["draft"]), 12000)
        self.assertLessEqual(len(requests), 4 * result["parts"])

    def test_short_qa_gets_checked_instead_of_accepting_a_single_overview(self):
        self.work["segments"] = [{"text": "提问：断网如何处理？"}, {"text": "缓存两小时。"}]
        with self.assertRaises(OutputValidationError):
            self.write(lambda *_: {"markdown": "讨论了功能。"})
        self.assertFalse(self.saved)

    def test_rejected_coverage_is_not_cached(self):
        self.work["segments"] = synthetic_minutes(90)
        for error in ("duplicate", "bad_id", "unchecked", "gap"):
            def answer(stage, system, data):
                if stage == "summary_review":
                    return {"checked": [] if error == "unchecked" else [1], "gaps": ["未覆盖决定"]}
                response = topic(numbered(data))
                if error == "duplicate":
                    response["topics"] *= 2
                if error == "bad_id":
                    response["topics"][0]["evidence_ids"] = [0]
                return response
            with self.subTest(error=error), self.assertRaises(OutputValidationError):
                self.write(answer)
            self.assertFalse(self.saved)

    def test_truncation_splits_without_losing_raw_text_or_charging_unknown_again(self):
        self.work["segments"] = [{"text": "刚才的安排全部撤回。" * 2400}]
        received, checks = [], []
        def answer(stage, system, data):
            if "items" in data:
                return {"overview": "原有安排已撤回。", "revisions": []}
            lines = numbered(data)
            if stage == "summary_review":
                checks.extend(lines.values())
                return {"checked": [1], "gaps": []}
            received.append(len(lines))
            if len(received) == 1:
                raise OutputValidationError([], terminal=True, response={"finish_reason": "length"})
            return topic(lines, f"第{min(lines)}项原有安排已撤回。")
        self.assertIn("撤回", self.write(answer)["draft"])
        self.assertEqual(received[0], sum(received[1:3]))
        self.assertEqual("".join(checks), self.work["segments"][0]["text"])

    def test_limits_apply_to_each_request_and_cancellation_prevents_followup(self):
        for profile, limit in ((object(), 64000), (long_context_model(), 240000)):
            self.model.config = profile
            self.saved.clear()
            segments = [{"text": ('𠮷"\\' * 1000) + "原定安排撤回。"}] * 14
            self.work["segments"] = segments
            requests = []
            def answer(stage, system, data):
                requests.append(len(json.dumps(data, ensure_ascii=False).encode()))
                self.assertLessEqual(requests[-1], limit)
                return fixture_reply(data)
            self.write(answer)
            calls, size = draft_estimate_stats(segments, model=profile)
            self.assertEqual(len(requests), calls)
            self.assertGreaterEqual(size, sum(requests))
            self.assertEqual((calls, size), minutes_budget.segment_estimate_stats(segments, draft=True, model=profile))
        self.work.update(segments=synthetic_minutes(90), cancel_event=threading.Event())
        self.saved.clear()
        def cancel(stage, system, data):
            self.work["cancel_event"].set()
            return fixture_reply(data)
        with self.assertRaises(_StageCancelled):
            self.write(cancel)
        self.assertFalse(self.saved)

    def test_long_context_is_scoped_to_route_and_model(self):
        profile = long_context_model()
        self.assertEqual(240000, draft_input_limit(profile))
        for changes in ({"name": "synthetic"}, {"base_url": "https://example.invalid/zen/go/v1"},
                        {"provider": "deepseek"}, {"thinking": "enabled"}):
            self.assertEqual(64000, draft_input_limit(profile.model_copy(update=changes)))

    def test_no_synthetic_playback_links_or_checkbox_tasks_in_the_document(self):
        calls = []

        def answer(stage, system, data):
            calls.append(stage)
            if len(calls) == 1:
                raise json.JSONDecodeError("plain", "## 讨论\n[01:22](vera://占位)", 0)
            return {"markdown": "## 后续工作\n- [ ] 复核样稿。"}

        # Exercise the plain-Markdown fallback after a received response.
        def received(system, data, **kwargs):
            kwargs["on_response"]()
            self.assertNotIn("占位", str(data))
            return answer(self.model._usage_local.stage, system, data)

        with patch.object(self.model, "call", side_effect=received):
            self.assertEqual("## 后续工作\n- 复核样稿。", self.model.summarize(self.work)["draft"])
        self.assertEqual(["summary_overview"] * 2, calls)

class DocumentTransportTests(TestCase):
    launch = transport.MinutesTransportTests.launch
    exercise = transport.MinutesTransportTests.exercise

    def queue_long_meeting(self, profile=None):
        self.launch()
        self.wb.capabilities["model_request_limit"] = 40
        self.wb.cancel_minutes(self.owner, self.mid, self.work["meeting"]["summary"]["generation"])
        if profile is not None:
            settings = self.wb.provider_settings
            settings.current = settings.current.model_copy(update={"model": profile})
            self.wb.meeting_ask.sync_recipient()
            self.model.config = profile
        self.mid = self.wb.create(self.owner, NewMeeting(title="合成长会", data_scope="synthetic"))["id"]
        for i in range(6):
            self.wb.utterance(self.owner, self.mid, Utterance(text="甲" * 4000, segment_id=f"s{i}"))
        self.wb.control(self.owner, self.mid, "end")

    def send_document(self, index, data):
        result = fixture_reply(data)
        response = transport.response()
        value = response.json()
        value["choices"][0]["message"]["content"] = json.dumps(result)
        response._content = json.dumps(value).encode()
        return response

    def test_preflight_and_actual_billing_include_final_composition(self):
        self.queue_long_meeting()
        self.wb.capabilities["model_request_limit"] = 6
        self.assertIsNone(self.wb.summary_work(self.agent))
        with self.wb.store.read_transaction(fenced=True) as db:
            summary = self.wb.store._get(db, "wb_meeting", self.mid)["summary"]
        self.assertEqual("minutes_call_limit_insufficient", summary["error_details"]["code"])
        self.assertEqual(0, summary["attempt"]["request_no"])
        self.wb.capabilities["model_request_limit"] = 7
        self.wb.retry_summary(self.owner, self.mid, regenerate=True, v2=True, draft_only=True)
        self.work = self.wb.summary_work(self.agent)

        progress = []

        def send(index, data):
            response = self.client.get(f"/live/v2/meetings/{self.mid}/minutes?section=focus",
                                       headers={"Authorization": "Bearer fixture-owner-0"})
            progress.append(response.json["progress"])
            return self.send_document(index, data)

        self.exercise(send)
        self.assertEqual({"metered": 7}, self.charges)
        self.assertEqual("completed", self.summary["state"])
        self.assertEqual(7, self.attempt["request_no"])
        self.assertEqual("overview", self.attempt["request_phase"])
        self.assertEqual(list(range(1, 8)), [item["requests"] for item in progress])
        self.assertEqual({"overview"}, {item["phase"] for item in progress})
        self.assertEqual({self.attempt["started_at"]}, {item["started_at"] for item in progress})
        self.assertEqual(0, self.pages)

    def test_draft_estimate_and_checkpoint_after_changing_settings(self):
        profile = long_context_model().model_copy(update={"api_key": "fixture"})
        self.queue_long_meeting(profile.model_copy(update={"thinking": "enabled"}))
        wb = self.wb
        work = wb.summary_work(self.agent)
        settings = wb.provider_settings
        original = settings.current
        changed = original.model_copy(update={"model": profile, "revision": original.revision + 1})
        wb.capabilities.update(original.capabilities())
        key = (READING_PASS, 1)
        old = minutes_service.page_callbacks(wb, self.agent, work)
        old["save_page"](*key, {"evidence_ids": [1]})
        self.assertIsNotNone(old["load_page"](*key))

        # Same SQLite snapshot. A model change alone must invalidate the estimate.
        with wb.store.read_transaction(fenced=True) as db:
            def estimate():
                return minutes_service._budget_estimate_stats(wb, db, work["meeting"])

            self.assertEqual((7, 7 * 64000), estimate())
            settings.current = changed
            wb.capabilities.update(changed.capabilities())
            self.assertEqual((7, 6 * 64000 + 240000), estimate())
        with self.assertRaises(LiveError):
            old["load_page"](*key)
        new = minutes_service.page_callbacks(wb, self.agent, work)
        self.assertIsNone(new["load_page"](*key))

    def test_refusal_after_one_correction_keeps_last_good_document_and_revision(self):
        self.launch()
        self.work["draft_only"] = True
        original = "本场决定先制作样稿。"
        self.wb.finish_summary(self.agent, self.work, {"draft": original})
        self.wb.retry_summary(self.owner, self.mid, regenerate=True, v2=True, draft_only=True)
        self.work = self.wb.summary_work(self.agent)

        def refuse(index, data):
            self.assertNotIn(original, str(data))
            self.assertNotIn("previous_response", data)
            response = transport.response()
            value = response.json()
            value["choices"][0]["message"]["content"] = (
                json.dumps({"markdown": "## 会议纪要\n很抱歉，无法整理本场会议。"})
                if index == 1 else "## 会议纪要\n未提供原始转写，请补充后再试。"
            )
            response._content = json.dumps(value).encode()
            return response

        self.exercise(refuse)
        self.assertEqual(2, len(self.calls))
        self.assertEqual("failed", self.summary["state"])
        self.assertFalse(self.attempt["accepted"])
        with self.wb.store.read_transaction(fenced=True) as db:
            meeting = self.wb.store._get(db, "wb_meeting", self.mid)
            document = minutes_service.read_draft(self.wb, db, meeting, self.owner["id"])
        self.assertEqual((original, 1, None), (document["markdown"], document["revision"], document["suggestion"]))

    def test_revoke_after_last_selection_blocks_final_request_and_clears_pages(self):
        self.queue_long_meeting()
        self.work = self.wb.summary_work(self.agent)
        page_callbacks = minutes_service.page_callbacks

        def revoke_after_save(*args):
            callbacks = page_callbacks(*args)
            save = callbacks["save_page"]

            def wrapped(phase, ix, data):
                save(phase, ix, data)
                if ix == 3:
                    self.wb.permissions(self.owner, self.mid, MeetingPermissions())

            return {**callbacks, "save_page": wrapped}

        with patch.object(minutes_service, "page_callbacks", side_effect=revoke_after_save):
            self.exercise(self.send_document)
        self.assertEqual(6, len(self.calls))
        self.assertEqual({"metered": 6}, self.charges)
        self.assertEqual("permission_revoked", self.summary["state"])
        self.assertEqual(0, self.pages)
