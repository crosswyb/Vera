"""Synthetic checks of the single-document writing path, including wire and lease guards."""

import json
import threading
from unittest import TestCase
from unittest.mock import patch

from live import minutes_budget, minutes_service
from live.failure_diagnostics import RequestOutcomeUnknown
from live.minutes_pipeline import READING_PASS, _StageCancelled, draft_estimate_stats, draft_pages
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


class DocumentWritingTests(TestCase):
    def setUp(self):
        self.model = TextModel(None, config=object())
        self.addCleanup(self.model.close)
        self.saved = {}
        self.work = {
            "minutes_v2_requested": True, "draft_only": True,
            "segments": [{"text": "讨论两条路线，尚未决定。"}],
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

    def test_unselected_spoken_waiver_is_kept_with_the_original_task(self):
        self.work["segments"] = synthetic_minutes(180)
        self.work["segments"][20] = {"text": "甲组周五交样稿。"}
        self.work["segments"][-12] = {"text": "只谈这一次。"}
        self.work["segments"][-11] = {"text": "甲组的样稿这次就免了。"}
        self.work["segments"][-10] = {"text": "乙组仍按原计划。"}
        self.work["segments"][-6] = {"text": "附表也先搁置。"}

        def answer(stage, system, data):
            if stage == "summary_extract":
                return {"evidence_ids": [1]}
            for i in (20, -12, -11, -10, -6):
                text = self.work["segments"][i]["text"]
                self.assertTrue(text in data["transcript"], text)
            return {"markdown": "甲组本次免交样稿，乙组按原计划执行。"}

        self.assertIn("免交", self.write(answer)["draft"])

    def test_omitted_correction_question_and_scope_survive_across_pages_and_resume(self):
        segments = synthetic_minutes(180)
        segments[12] = {"text": "甲组周五交样稿。"}
        segments[85] = {"text": "乙组周五交清单。"}
        segments[630] = {"text": "只在验收通过后提交。"}
        segments[804] = {"text": "甲组样稿的安排。"}
        segments[805] = {"text": "前面那个改下周一。"}
        segments[806] = {"text": "这次仅针对甲组。"}
        segments[930] = {"text": "乙每周任务是否也撤回？"}
        segments[931] = {"text": "乙的照旧。"}
        segments[992] = {"text": "不再交旧表。", "transcript_disputed": True}
        self.work["segments"] = segments
        phases = []

        def answer(stage, system, data):
            phases.append(stage)
            self.assertEqual({"transcript"}, set(data))
            if stage == "summary_extract":
                self.assertNotIn("先简述讨论过程", system)
                return {"evidence_ids": [1]}  # Deliberately miss every correction.
            self.assertIn("仅质疑", system)
            self.assertIn("先简述讨论过程", system)
            raw = data["transcript"]
            offsets = [raw.index(segments[i]["text"]) for i in (12, 85, 630, 804, 805, 806, 930, 931, 992)]
            self.assertEqual(sorted(offsets), offsets)
            self.assertIn("【有争议】不再交旧表。", raw)
            if phases.count(stage) == 1:
                raise RequestOutcomeUnknown()
            return {"markdown": "甲组改到下周一交样稿，乙组仍在周五交清单。"}

        with self.assertRaises(RequestOutcomeUnknown):
            self.write(answer)
        self.assertEqual({(READING_PASS, i): {"evidence_ids": [1]} for i in range(1, 4)}, self.saved)
        result = self.write(answer)
        self.assertEqual(["summary_extract"] * 3 + ["summary_overview"] * 2, phases)
        self.assertEqual("甲组改到下周一交样稿，乙组仍在周五交清单。", result["draft"])

    def test_malformed_selection_has_one_safe_correction_and_cannot_become_a_checkpoint(self):
        self.work["segments"] = synthetic_minutes(90)
        calls = []

        def answer(stage, system, data):
            calls.append(stage)
            if len(calls) == 1:
                return {"evidence_ids": [1], "markdown": "不得回传占位"}
            self.assertIn("correction_instruction", data)
            return {"evidence_ids": [0, 123456]}

        with self.assertRaises(OutputValidationError):
            self.write(answer)
        self.assertEqual(["summary_extract"] * 2, calls)
        self.assertFalse(self.saved)
        self.saved[READING_PASS, 1] = {"evidence_ids": [123456]}
        with self.assertRaises(OutputValidationError):
            self.write(lambda *_: self.fail("无效断点不应触发派发"))

    def test_three_hours_of_common_fillers_leave_room_for_cross_page_changes(self):
        segments = synthetic_minutes(180)

        def put(index, text):
            segments[index] = {"text": text.ljust(40, "甲")}

        fillers = ("那个，继续看今天的图例。", "大家看到了吗？", "我们继续吧。",
                   "如果大家都听得见，接着往下看。", "没有别的，接着讲。")
        for i in range(0, len(segments), 3):
            put(i, fillers[(i // 3) % len(fillers)])
        boundary = len(next(draft_pages(segments)).splitlines())
        essentials = {
            25: "甲组周五交样稿。", boundary - 1: "前面那个样稿的日期，", boundary: "改到下周一。",
            623: "乙组只在验收通过后发布。", 644: "乙组的发布是不是也取消了？",
            645: "乙组的安排照旧。", 808: "旧版样表不用交了。", 1055: "丙组的发布安排撤回。",
        }
        for index, text in essentials.items():
            put(index, text)
        self.assertEqual(boundary, len(next(draft_pages(segments)).splitlines()))
        self.work["segments"] = segments
        lengths = []

        def answer(stage, system, data):
            lines = data["transcript"].splitlines()
            lengths.append(len(json.dumps(data["transcript"], ensure_ascii=False).encode()) - 2)
            if stage == "summary_extract":
                return {"evidence_ids": list(range(1, len(lines) + 1, 16))}
            for text in essentials.values():
                self.assertTrue(text in data["transcript"], text)
            return {"markdown": "甲组改到下周一交样稿，乙组安排照旧。"}

        self.write(answer)
        self.assertEqual(4, len(lengths))
        self.assertLessEqual(max(lengths), 64000)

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

    def test_dense_counterevidence_fails_before_charge_instead_of_truncation(self):
        self.work["segments"] = [{"text": "刚才的安排全部撤回。" * 2400}]
        with self.assertRaises(LiveError) as raised:
            self.write(lambda *_: self.fail("关键原话已经超限"))
        self.assertEqual("minutes_context_limit", raised.exception.details["code"])
        self.assertFalse(self.saved)

    def test_long_context_keeps_dense_changes_in_one_complete_document(self):
        segments = synthetic_minutes(280)
        for i in range(0, len(segments), 6):
            segments[i]["text"] = f"第{i}项安排先不执行，等确认后再议。".ljust(40, "乙")
        segments[0]["text"] = "下周一提交样件。"
        segments[-1]["text"] = "撤回首项安排，样件不用交了。"
        segments[777]["transcript_disputed"] = True
        self.work["segments"] = segments
        self.model.config = long_context_model()
        self.saved[READING_PASS, 1] = {"evidence_ids": [999999]}
        expected = "\n".join(("【有争议】" if s.get("transcript_disputed") else "") + s["text"]
                             for s in segments)
        calls = []

        def answer(stage, system, data):
            calls.append(stage)
            self.assertEqual({"transcript": expected}, data)
            return {"markdown": "样件提交安排已撤回。"}

        self.assertEqual({"parts": 1, "draft": "样件提交安排已撤回。"}, self.write(answer))
        self.assertEqual(["summary_overview"], calls)
        self.assertEqual((1, len(json.dumps(expected, ensure_ascii=False).encode()) - 2),
                         minutes_budget.segment_estimate_stats(segments, draft=True, model=self.model.config))

    def test_long_prompt_uses_escaped_input_size(self):
        self.model.config = long_context_model()
        for extra in ("", "a"):
            with self.subTest(extra=extra):
                self.work["segments"] = [{"text": '"' * 32_000 + extra}]

                def answer(stage, system, data):
                    self.assertEqual("summary_overview", stage)
                    self.assertEqual(bool(extra), "长会先核对" in system)
                    return {"markdown": "合成讨论。"}

                self.write(answer)

    def test_long_context_is_scoped_to_route_and_model(self):
        profile = long_context_model()
        self.work["segments"] = [{"text": "刚才的安排全部撤回。" * 2400}]
        for changes in ({"name": "synthetic"}, {"base_url": "https://example.invalid/zen/go/v1"},
                        {"provider": "deepseek"}, {"thinking": "enabled"}):
            self.model.config = profile.model_copy(update=changes)
            with self.assertRaises(LiveError) as raised:
                self.write(lambda *_: self.fail("未知容量不能直接发送长文"))
            self.assertEqual("minutes_context_limit", raised.exception.details["code"])

    def test_long_context_falls_back_to_stable_pages_and_bounded_merge(self):
        self.model.config = long_context_model()
        segments = synthetic_minutes(400)
        for i in range(0, len(segments), 8):
            segments[i]["text"] = f"第{i}项安排撤回。".ljust(40, "甲")
        self.work["segments"] = segments
        original_pages = list(draft_pages(segments))
        calls = []

        def answer(stage, system, data):
            body = data["transcript"]
            calls.append(len(json.dumps(body, ensure_ascii=False).encode()) - 2)
            if stage == "summary_extract":
                unnumbered = "\n".join(line.split(" ", 1)[1] for line in body.splitlines())
                self.assertEqual(original_pages[len(calls) - 1], unnumbered)
                return {"evidence_ids": [1]}
            self.assertGreater(calls[-1], 64_000)
            self.assertLessEqual(calls[-1], 240_000)
            self.assertEqual(300, body.count("安排撤回"))
            return {"markdown": "原安排已撤回。"}

        self.write(answer)
        count, size = draft_estimate_stats(segments, model=self.model.config)
        self.assertEqual(len(original_pages) + 1, count)
        self.assertEqual(count, len(calls))
        self.assertGreaterEqual(size, sum(calls))
        self.work["segments"] = [{"text": "全部撤回。" * 17000}]
        with self.assertRaises(LiveError) as raised:
            self.write(lambda *_: self.fail("不可截断撤回或超限派发"))
        self.assertEqual("minutes_context_limit", raised.exception.details["code"])

    def test_overfull_selection_can_be_retried_without_replaying_accepted_pages(self):
        self.work["segments"] = synthetic_minutes(90)
        calls = []

        def answer(stage, system, data):
            calls.append(stage)
            if stage == "summary_overview":
                return {"markdown": "完整纪要。"}
            if len(calls) > 2:
                return {"evidence_ids": [1]}
            return {"evidence_ids": list(range(1, len(data["transcript"].splitlines()) + 1))}

        with self.assertRaises(LiveError) as raised:
            self.write(answer)
        self.assertEqual("minutes_context_limit", raised.exception.details["code"])
        self.assertEqual([(READING_PASS, 1)], list(self.saved))
        self.assertEqual("完整纪要。", self.write(answer)["draft"])
        self.assertEqual(["summary_extract"] * 3 + ["summary_overview"], calls)

    def test_checkpoint_preserves_room_for_each_later_page_and_reselects_stale_overflow(self):
        self.work["segments"] = [{"text": "合成发言。".ljust(180, "甲")}] * 255
        first, second = list(range(3, 61, 3)), [1] + list(range(4, 53, 3))
        calls = []
        last_id = 1

        def answer(stage, system, data):
            if stage == "summary_overview":
                return {"markdown": "整场合成纪要。"}
            calls.append(len(data["transcript"].splitlines()))
            if len(calls) <= 2:
                ids = (first, second)[len(calls) - 1]
            else:
                ids = [11] if calls[-1] == 117 else [last_id]
            return {"evidence_ids": ids}

        with self.assertRaises(LiveError) as raised:
            self.write(answer)
        self.assertEqual("minutes_context_limit", raised.exception.details["code"])
        self.assertEqual([117, 117], calls)
        self.assertEqual({(READING_PASS, 1): {"evidence_ids": first}}, self.saved)
        # Simulate a checkpoint accepted before later pages had a reservation.
        for last_id in range(1, 22):
            with self.subTest(last_id=last_id):
                self.saved[READING_PASS, 2] = {"evidence_ids": second}
                self.saved.pop((READING_PASS, 3), None)
                previous = len(calls)
                self.assertEqual("整场合成纪要。", self.write(answer)["draft"])
                self.assertEqual([117, 21], calls[previous:])
                self.assertEqual({"evidence_ids": [11]}, self.saved[READING_PASS, 2])
                self.assertEqual({"evidence_ids": [last_id]}, self.saved[READING_PASS, 3])

    def test_cancellation_between_selection_and_merge_stops_final_dispatch(self):
        self.work.update(segments=synthetic_minutes(90), cancel_event=threading.Event())
        phases = []

        def answer(stage, system, data):
            phases.append(stage)
            if len(phases) == 2:
                self.work["cancel_event"].set()
            return {"evidence_ids": [1]}

        with self.assertRaises(_StageCancelled):
            self.write(answer)
        self.assertEqual(["summary_extract"] * 2, phases)

    def test_estimated_calls_cover_both_selection_and_bounded_final_input(self):
        for segments, count in ((synthetic_minutes(90), 3), (synthetic_minutes(180), 4),
                                ([{"text": "𠮷" * 18000}], 3), ([{"text": '"\\' * 19000}], 3)):
            with self.subTest(characters=len(segments[0]["text"]), segments=len(segments)):
                self.work["segments"] = segments
                self.saved.clear()
                bodies = []

                def answer(stage, system, data):
                    bodies.append(len(json.dumps(data["transcript"], ensure_ascii=False).encode()) - 2)
                    return {"evidence_ids": [1]} if stage == "summary_extract" else {"markdown": "合成纪要。"}

                self.write(answer)
                self.assertEqual(count, len(bodies))
                self.assertLessEqual(max(bodies), 64000)
                calls, size = minutes_budget.segment_estimate_stats(segments, draft=True)
                self.assertEqual((calls, size), draft_estimate_stats(segments))
                self.assertEqual(count, calls)
                self.assertGreaterEqual(size, sum(bodies))
                self.assertEqual("".join(s["text"] for s in segments),
                                 "".join(draft_pages(segments)).replace("\n", ""))


class DocumentTransportTests(TestCase):
    launch = transport.MinutesTransportTests.launch
    exercise = transport.MinutesTransportTests.exercise

    def queue_long_meeting(self, profile=None):
        self.launch()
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
        self.assertEqual({"transcript"}, set(data))
        result = {"evidence_ids": [1]} if index < 3 else {"markdown": "全场合成纪要。"}
        response = transport.response()
        value = response.json()
        value["choices"][0]["message"]["content"] = json.dumps(result)
        response._content = json.dumps(value).encode()
        return response

    def test_preflight_and_actual_billing_include_final_composition(self):
        self.queue_long_meeting()
        self.wb.capabilities["model_request_limit"] = 2
        self.assertIsNone(self.wb.summary_work(self.agent))
        with self.wb.store.read_transaction(fenced=True) as db:
            summary = self.wb.store._get(db, "wb_meeting", self.mid)["summary"]
        self.assertEqual("minutes_call_limit_insufficient", summary["error_details"]["code"])
        self.assertEqual(0, summary["attempt"]["request_no"])
        self.wb.capabilities["model_request_limit"] = 3
        self.wb.retry_summary(self.owner, self.mid, regenerate=True, v2=True, draft_only=True)
        self.work = self.wb.summary_work(self.agent)

        progress = []

        def send(index, data):
            response = self.client.get(f"/live/v2/meetings/{self.mid}/minutes?section=focus",
                                       headers={"Authorization": "Bearer fixture-owner-0"})
            progress.append(response.json["progress"])
            return self.send_document(index, data)

        self.exercise(send)
        self.assertEqual({"metered": 3}, self.charges)
        self.assertEqual("completed", self.summary["state"])
        self.assertEqual(3, self.attempt["request_no"])
        self.assertEqual("overview", self.attempt["request_phase"])
        self.assertEqual([1, 2, 3], [item["requests"] for item in progress])
        self.assertEqual({"overview"}, {item["phase"] for item in progress})
        self.assertEqual({self.attempt["started_at"]}, {item["started_at"] for item in progress})
        self.assertEqual(0, self.pages)

    def test_long_context_preflight_and_meter_agree_on_one_request(self):
        self.queue_long_meeting(long_context_model().model_copy(update={"api_key": "fixture"}))
        self.wb.capabilities["model_request_limit"] = 1
        self.work = self.wb.summary_work(self.agent)
        self.assertTrue(self.work["draft_only"])
        with self.wb.store.read_transaction(fenced=True) as db:
            stats = minutes_service._budget_estimate_stats(self.wb, db, self.work["meeting"])
        self.assertEqual((1, 72_010), stats)

        def send(index, data):
            self.assertEqual("\n".join(["甲" * 4000] * 6), data["transcript"])
            return self.send_document(3, data)

        self.exercise(send)
        self.assertEqual("completed", self.summary["state"])
        self.assertEqual({"metered": 1}, self.charges)
        self.assertEqual(1, self.attempt["request_no"])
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
                return minutes_service._budget_estimate_stats(wb, db, work["meeting"])[0]

            self.assertEqual(3, estimate())
            settings.current = changed
            wb.capabilities.update(changed.capabilities())
            self.assertEqual(1, estimate())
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
                if ix == 2:
                    self.wb.permissions(self.owner, self.mid, MeetingPermissions())

            return {**callbacks, "save_page": wrapped}

        with patch.object(minutes_service, "page_callbacks", side_effect=revoke_after_save):
            self.exercise(self.send_document)
        self.assertEqual(2, len(self.calls))
        self.assertEqual({"metered": 2}, self.charges)
        self.assertEqual("permission_revoked", self.summary["state"])
        self.assertEqual(0, self.pages)
