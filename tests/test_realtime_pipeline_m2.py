"""Tests for M2: DashScope vocabulary sync and Pass-2 transcript refinement."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from live.speech_settings import DashScopeVocabularySync, SpeechCloudConfig, SpeechSettings
from live.transcript_refiner import (
    TranscriptRefinementEdit,
    apply_deterministic_glossary_fixes,
    validate_refinement,
)
from live.workbench_contracts import MeetingPermissions, NewMeeting, Utterance
from live_api import create_app


class _VocabResponse:
    def __init__(self, status_code=200, vocab_id="vocab-vera-001"):
        self.status_code = status_code
        self._vocab_id = vocab_id

    def json(self):
        return {"output": {"vocabulary_id": self._vocab_id}}


class M2TranscriptionTest(unittest.TestCase):
    def test_dashscope_session_includes_vocabulary_id_only_when_configured(self):
        base = SpeechSettings().model_validate({
            "providers": {"dashscope": {"base_url": "https://dashscope.aliyuncs.com", "api_key": "k"}},
        })
        self.assertNotIn("vocabulary_id", base.session("dashscope", "live"))
        with_vocab = SpeechSettings().model_validate({
            "providers": {"dashscope": {"base_url": "https://dashscope.aliyuncs.com", "api_key": "k", "vocabulary_id": "v123"}},
        })
        self.assertNotIn("vocabulary_id", with_vocab.session("dashscope", "live"))
        configured = base.edited("dashscope", SpeechCloudConfig(vocabulary_id="v123"))
        self.assertEqual(configured.session("dashscope", "live")["vocabulary_id"], "v123")
        self.assertNotIn("vocabulary_id", configured.session("dashscope", "file"))

    def test_vocabulary_sync_extracts_terms_caches_and_fails_open(self):
        sync = DashScopeVocabularySync()
        terms = sync.extract_terms(
            memory_entries=[{"subject": "DashScope"}, {"key": "fun-asr-realtime"}],
            preferred_terms=[{"term": "DeepSeek"}, {"term": "DashScope"}],
            meeting_title="AICC 语音转写评审",
        )
        self.assertEqual(terms[:3], ["DashScope", "fun-asr-realtime", "DeepSeek"])
        self.assertIn("AICC", terms)

        with patch("requests.Session.post", return_value=_VocabResponse()) as post:
            v1 = sync.sync("https://dashscope.aliyuncs.com", "k", "fun-asr-realtime", terms)
            v2 = sync.sync("wss://dashscope.aliyuncs.com/api-ws/v1/inference", "k", "fun-asr-realtime", list(reversed(terms)))
        self.assertEqual((v1, v2), ("vocab-vera-001", "vocab-vera-001"))
        self.assertEqual(post.call_count, 1)

        with patch("requests.Session.post", side_effect=OSError("offline")):
            self.assertEqual(sync.sync("https://dashscope.aliyuncs.com", "k", "fun-asr-realtime", ["NewTerm"]), "")

    def test_refinement_guardrails_reject_paraphrasing_and_number_loss(self):
        self.assertTrue(validate_refinement("用低扑sick的接口", "用DeepSeek的接口", ["DeepSeek"]))
        self.assertTrue(validate_refinement("支持raw content字段", "支持raw_content字段", ["raw_content"]))
        self.assertFalse(validate_refinement("预算需要1200万元", "预算需要两千万元", []))
        self.assertFalse(validate_refinement("短句", "这是一段被模型强行扩写出来的长结论。", []))
        self.assertEqual(
            apply_deterministic_glossary_fixes("请打开 fan asr 和 raw content。", ["raw_content"]),
            "请打开 fan asr 和 raw_content。",
        )

    def test_refinement_preserves_values_order_count_sign_and_unit(self):
        accepted = (
            ("首批８台、复核 8 台，延迟 350 毫秒，使用低扑sick。",
             "首批8台、复核8台，延迟350毫秒，使用DeepSeek。"),
            ("约－2.5℃，在 2026／12／18 08：30 检查raw content。",
             "约-2.5℃，在2026/12/18 08:30检查raw_content。"),
            ("预估两百万元，按 A100 规格核对raw content。", "预估两百万元，按A100规格核对raw_content。"),
            ("大约零下５度，用低扑sick核对五点六和3千瓦时。", "大约零下5度，用DeepSeek核对五点六和3千瓦时。"),
            ("预计比例是百分之五，误差千分之负五点六，按raw content复查。",
             "预计比例是百分之五，误差千分之负五点六，按raw_content复查。"),
            ("误差约千分之 5.6 及百分之 五点六，按raw content复核。",
             "误差约千分之5.6及百分之五点六，按raw_content复核。"),
            ("抽样比例为三分之二，失败率５．５％，按raw content核实。",
             "抽样比例为三分之二，失败率5.5%，按raw_content核实。"),
            ("已完成这部分之后按raw content核对。", "已完成这部分之后按raw_content核对。"),
        )
        rejected = (
            ("本轮记录8台和12台，复查仍记8台。", "本轮记录12台和8台，复查仍记8台。"),
            ("本轮抽查8台，复核还是8台。", "本轮抽查8台，复核还是8台、8台。"),
            ("测得-2.5℃，请用设备本机数据核对。", "测得+2.5℃，请用设备本机数据核对。"),
            ("预算约人民币1200元，另有备用。", "预算约人民币1200万元，另有备用。"),
            ("首次记录在2026/12/18 08:30，需核实。", "首次记录在2026/12/18 08:35，需核实。"),
            ("预估两百万元，仅供内部复核。", "预估二百万元，仅供内部复核。"),
            ("当前记录是待估金额，需核实。", "当前记录是约300元，需核实。"),
            ("同一术语指标至多80%，请确认。", "同一术语指标至少80%，请确认。"),
            ("车间记录为零下5度，请复核温度。", "车间记录为5度，请复核温度。"),
            ("室外大约零下五，请在入库前复核。", "室外大约零上五，请在入库前复核。"),
            ("本月检测读数为五点六，建议再次复核。", "本月检测读数为五点七，建议再次复核。"),
            ("现场累计用电量为3千瓦时，请核对表计。", "现场累计用电量为3千瓦，请核对表计。"),
            ("设备运行温度稳定在五摄氏度，请复核。", "设备运行温度稳定在五华氏度，请复核。"),
            ("目标合格率为百分之五，数字需核对。", "目标合格率为百分之六，数字需核对。"),
            ("误差为千分之五点六，数据仍需复核。", "误差为千分之五点七，数据仍需复核。"),
            ("误差为千分之负五点六，数据仍需复核。", "误差为千分之正五点六，数据仍需复核。"),
            ("本期抽样比例为三分之二，仍需复核。", "本期抽样比例为三分之一，仍需复核。"),
            ("方案风险为百分之五，暂用参考线。", "方案风险为千分之五，暂用参考线。"),
            ("失败阈值为5.5%，对账后请确认。", "失败阈值为5.6‰，对账后请确认。"),
        )
        for raw, revised in accepted:
            with self.subTest(raw=raw):
                self.assertTrue(validate_refinement(raw, revised, ("DeepSeek", "raw_content")))
        for raw, revised in rejected:
            with self.subTest(raw=raw, revised=revised):
                self.assertFalse(validate_refinement(raw, revised))

    def test_fixture_numbered_name_and_duration_keep_their_actual_values(self):
        path = Path(__file__).parent / "fixtures/realtime-asr-refinement.jsonl"
        examples = {item["id"]: item for item in map(json.loads, path.read_text().splitlines())}
        for name, old_number, different_number in (("asr-04", "9001", "9002"), ("asr-05", "300", "350")):
            item = examples[name]
            with self.subTest(name=name):
                raw, expected, glossary = item["raw_text"], item["gold_text"], item["glossary"]
                self.assertTrue(validate_refinement(raw, expected, glossary))
                self.assertFalse(validate_refinement(raw, expected.replace(old_number, different_number), glossary))
        iso = examples["asr-04"]
        self.assertFalse(validate_refinement(iso["raw_text"], iso["gold_text"]))
        self.assertFalse(validate_refinement(
            "核对艾斯欧零九零零幺标准条款。", "核对ISO 9001标准条款。", ["ISO 9001"],
        ))

    def test_common_measurement_units_do_not_collapse(self):
        for left, right in (
            ("5兆帕", "5千帕"),
            ("5 MPa", "5 mPa"),
            ("5毫升", "5升"),
            ("5 mL", "5 ML"),
            ("5立方米", "5立方厘米"),
            ("5 min", "5 s"),
            ("5微秒", "5毫秒"),
            ("5 GB", "5 MB"),
            ("5 GB", "5 Gb"),
            ("5 GB", "5 GiB"),
            ("5 MW", "5 mW"),
            ("5 MWh", "5 mWh"),
            ("5 MHz", "5 mHz"),
        ):
            with self.subTest(left=left, right=right):
                before = f"按低扑sick的约定重查读数{left}，按原单再确认。"
                accepted = before.replace("低扑sick", "DeepSeek").replace(left, left.replace(" ", ""))
                self.assertTrue(validate_refinement(before, accepted, ["DeepSeek"]))
                changed = accepted.replace(left.replace(" ", ""), right)
                self.assertFalse(validate_refinement(before, changed, ["DeepSeek"]))

    def test_refiner_commits_an_exact_title_grounded_spoken_identifier(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = create_app(root / "state.sqlite3", {
                "TESTING": True,
                "WORKBENCH_ROOT": root / "meetings",
                "WORKBENCH_CAPABILITIES": {"model_enabled": True, "live_asr_refinement": True},
            })
            wb = app.extensions["workbench"]
            members = wb.store.seed(fixture=True)["members"]
            owner, agent = [wb.store.authenticate(m["token"]) for m in (members[0], members[-1])]
            mid = wb.create(owner, NewMeeting(title="ISO 9001 标准评审", data_scope="real",
                permissions=MeetingPermissions(model=True)))["id"]
            raw = "我们之前约定的艾斯欧九零零幺标准条款需要重新核对一下。"
            wb.utterance(owner, mid, Utterance(segment_id="standard", text=raw))
            work = wb.refiner_work(agent)
            # The new numbered-title check is local, not a new outbound hotword.
            self.assertNotIn("ISO 9001", work["glossary"])
            segment = work["segments"][0]
            fixed = raw.replace("艾斯欧九零零幺", "ISO 9001")
            changed = wb.apply_transcript_refinements(agent, work, [
                TranscriptRefinementEdit(segment_id=segment["id"], revision=segment["revision"], corrected_text=fixed),
            ])
            self.assertEqual(changed, [segment["id"]])
            saved = wb.snapshot(owner, mid)["segments"][0]
            self.assertEqual((saved["text"], saved["raw_asr_text"], saved["revision"]), (fixed, raw, 2))

    def test_pass2_refinement_updates_segment_and_preserves_raw_asr_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = create_app(root / "state.sqlite3", {
                "TESTING": True,
                "WORKBENCH_ROOT": root / "meetings",
                "WORKBENCH_CAPABILITIES": {"model_enabled": True, "live_asr_refinement": True},
            })
            wb = app.extensions["workbench"]
            members = wb.store.seed(fixture=True)["members"]
            owner, agent = [wb.store.authenticate(m["token"]) for m in (members[0], members[-1])]
            mid = wb.create(owner, NewMeeting(title="DeepSeek AICC 会议", data_scope="real", permissions=MeetingPermissions(model=True)))["id"]
            wb.utterance(owner, mid, Utterance(segment_id="seg-1", text="我们今天重点聊一下低扑sick和太维力搜索的raw content字段。"))
            original_number = "本场复核预算为元 100，备用仍记 100，请用本机原稿。"
            wb.utterance(owner, mid, Utterance(segment_id="seg-2", text=original_number))
            original_ratio = "本期预计差错率为千分之五点六，用原稿复查。"
            wb.utterance(owner, mid, Utterance(segment_id="seg-3", text=original_ratio))
            work = wb.refiner_work(agent)
            self.assertIsNotNone(work)
            seg = next(item for item in work["segments"] if "低扑sick" in item["text"])
            amount = next(item for item in work["segments"] if item["text"] == original_number)
            ratio = next(item for item in work["segments"] if item["text"] == original_ratio)
            edits = [
                TranscriptRefinementEdit(
                    segment_id=seg["id"], revision=seg["revision"],
                    corrected_text="我们今天重点聊一下DeepSeek和Tavily搜索的raw_content字段。",
                    reason="term",
                ),
                TranscriptRefinementEdit(
                    segment_id=amount["id"], revision=amount["revision"],
                    corrected_text="本场复核预算为元 100，备用改记 1000，请用本机原稿。",
                    reason="homophone",
                ),
                TranscriptRefinementEdit(
                    segment_id=ratio["id"], revision=ratio["revision"],
                    corrected_text="本期预计差错率为千分之五点七，用原稿复查。",
                    reason="homophone",
                ),
            ]
            changed = wb.apply_transcript_refinements(agent, work, edits)
            self.assertEqual(changed, [seg["id"]])
            snap = wb.snapshot(owner, mid)
            updated = next(item for item in snap["segments"] if item["id"] == seg["id"])
            kept_amount = next(item for item in snap["segments"] if item["id"] == amount["id"])
            kept_ratio = next(item for item in snap["segments"] if item["id"] == ratio["id"])
            self.assertEqual(updated["revision"], 2)
            self.assertTrue(updated["asr_refined"])
            self.assertIn("DeepSeek", updated["text"])
            self.assertIn("raw_content", updated["text"])
            self.assertIn("低扑sick", updated["raw_asr_text"])
            self.assertEqual(kept_amount["text"], original_number)
            self.assertEqual(kept_amount["revision"], amount["revision"])
            self.assertEqual(kept_ratio["text"], original_ratio)
            self.assertEqual(kept_ratio["revision"], ratio["revision"])
            # Already refined segments are not re-claimed
            self.assertIsNone(wb.refiner_work(agent))

    def test_refinement_uses_current_or_public_terms_and_local_asr_keeps_project_hotwords(self):
        from live.transcript_refiner import extract_glossary_terms
        raw = "我们这期接入了低普西克的推理接口，延迟要压到 350 毫秒以内，另外达什斯科普的方ASR实时转写支持热词表吗？"
        refined = "我们这期接入了 DeepSeek 的推理接口，延迟要压到 350 毫秒以内，另外 DashScope 的 Fun-ASR 实时转写支持热词表吗？"
        self.assertTrue(validate_refinement(raw, refined, glossary=()))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = create_app(root / "state.sqlite3", {
                "TESTING": True,
                "WORKBENCH_ROOT": root / "meetings",
                "WORKBENCH_CAPABILITIES": {"model_enabled": True},
            })
            wb = app.extensions["workbench"]
            members = wb.store.seed(fixture=True)["members"]
            owner = wb.store.authenticate(members[0]["token"])
            mid = wb.create(owner, NewMeeting(title="Fun-ASR 讨论", data_scope="synthetic"))["id"]
            with wb.store.transaction() as db:
                wb.store._put(db, "wb_business_memory_settings", owner["project_id"], {"enabled": True})
                wb.store._put(db, "wb_business_memory_entry", "mem-1", {
                    "id": "mem-1", "project_id": owner["project_id"], "state": "active", "kind": "term",
                    "subject": "DashScope", "key": "DeepSeek",
                })
                terms = extract_glossary_terms(wb, db, wb._meeting(db, owner, mid))
            self.assertIn("DashScope", terms)
            self.assertIn("DeepSeek", terms)

            # Real meetings must NOT pull business_memory into cloud LLM refiner glossary when realtime=False
            real_mid = wb.create(
                owner,
                NewMeeting(title="正式评审会议", data_scope="real", permissions=MeetingPermissions(model=True)),
            )["id"]
            with wb.store.transaction() as db:
                wb.store._put(
                    db,
                    "wb_business_memory_settings",
                    owner["project_id"],
                    {"enabled": True, "realtime": False},
                )
                wb.store._put(db, "wb_business_memory_entry", "mem-secret", {
                    "id": "mem-secret",
                    "project_id": owner["project_id"],
                    "state": "active",
                    "kind": "term",
                    "subject": "SecretProjAlpha",
                    "key": "SecretKeyBeta",
                })
                real_meeting = wb._meeting(db, owner, real_mid)
                terms_disabled_rt = extract_glossary_terms(wb, db, real_meeting)
                local_terms = __import__(
                    "live.transcript_refiner", fromlist=["collect_speech_hotwords"]
                ).collect_speech_hotwords(wb, db, real_meeting)
                wb.store._put(
                    db,
                    "wb_business_memory_settings",
                    owner["project_id"],
                    {"enabled": True, "realtime": True},
                )
                terms_enabled_rt = extract_glossary_terms(wb, db, real_meeting)

            self.assertNotIn("SecretProjAlpha", terms_disabled_rt)
            self.assertNotIn("SecretKeyBeta", terms_disabled_rt)
            # Local qwen_local hotwords stay available on-device when enabled=True
            self.assertIn("SecretProjAlpha", local_terms)
            # An undifferentiated vocabulary is not a selection bound to this text-model recipient.
            self.assertNotIn("SecretProjAlpha", terms_enabled_rt)
            self.assertIn("DeepSeek", terms_enabled_rt)
            self.assertIn("正式评审会议", terms_enabled_rt)


if __name__ == "__main__":
    unittest.main()
