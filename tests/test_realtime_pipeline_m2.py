"""Tests for M2: DashScope vocabulary sync and Pass-2 transcript refinement."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from live.speech_settings import DashScopeVocabularySync, SpeechSettings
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
        self.assertEqual(with_vocab.session("dashscope", "live")["vocabulary_id"], "v123")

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
            v2 = sync.sync("https://dashscope.aliyuncs.com", "k", "fun-asr-realtime", list(reversed(terms)))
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
            work = wb.refiner_work(agent)
            self.assertIsNotNone(work)
            seg = work["segments"][0]
            edits = [TranscriptRefinementEdit(
                segment_id=seg["id"],
                revision=seg["revision"],
                corrected_text="我们今天重点聊一下DeepSeek和Tavily搜索的raw_content字段。",
                reason="term",
            )]
            changed = wb.apply_transcript_refinements(agent, work, edits)
            self.assertEqual(changed, [seg["id"]])
            snap = wb.snapshot(owner, mid)
            updated = snap["segments"][0]
            self.assertEqual(updated["revision"], 2)
            self.assertTrue(updated["asr_refined"])
            self.assertIn("DeepSeek", updated["text"])
            self.assertIn("raw_content", updated["text"])
            self.assertIn("低扑sick", updated["raw_asr_text"])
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
