"""Active meeting evidence selection and local-only historical scope."""

import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

from live.meeting_ask_evidence import MeetingAskEvidence, asks_history, is_followup
from live.store import LiveError
from live.workbench_contracts import NewMeeting, Utterance
from live_api import create_app


class MeetingAskEvidenceTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        app = create_app(root / "state.sqlite3", {"TESTING": True, "WORKBENCH_ROOT": root / "meetings"})
        self.store = app.extensions["live_store"]
        self.addCleanup(self.store.close)
        self.wb = app.extensions["workbench"]
        self.owner = self.store.seed(fixture=True)["members"][0]
        self.search = MeetingAskEvidence(self.wb)
        self.origin = self.meeting("当前会议", 27)

    def meeting(self, title, day, text="", *, principal=None, state="active"):
        principal = principal or self.owner
        meeting = self.wb.create(principal, NewMeeting(title=title, data_scope="synthetic"))
        if text:
            self.wb.utterance(principal, meeting["id"], Utterance(segment_id="s", text=text))
        with self.store.transaction() as db:
            record = self.wb._meeting(db, principal, meeting["id"])
            record.update(created_at=datetime(2026, 11, day, 10).timestamp(), state=state)
            self.wb._save(db, record)
        return meeting["id"]

    def store_segment(self, db, event_seq, text, *, state="final", source="file"):
        segment = {"meeting_id": self.origin, "segment_id": f"local-{event_seq}", "revision": 1,
                   "event_seq": event_seq, "type": "transcript." + state, "text": text,
                   "audio_start_ms": event_seq * 1000, "audio_end_ms": event_seq * 1000 + 900, "source": source}
        self.store._put(db, "wb_segment", f"{self.origin}:{segment['segment_id']}", segment)

    def test_current_selection_keeps_early_proposal_and_distant_final_decision(self):
        with self.store.transaction() as db:
            self.store_segment(db, 1, "星河验收的早期提议是每周只看一次。")
            for i in range(2, 272):
                self.store_segment(db, i, "大家在讨论其他事项。")
            for i in range(20, 26):
                self.store_segment(db, i, "星河验收先按旧方案，等开完会再确认。")
            self.store_segment(db, 251, "那就不采用第一版，最终按第二版交付。")
            self.store_segment(db, 272, "星河验收只看第一版", state="interim")
            self.store_segment(db, 273, "星河验收仍是第一版", state="retracted")
            meeting = self.wb._meeting(db, self.owner, self.origin)
            self.wb._save(db, {**meeting, "state": "ended"})
        result = self.search.select(self.owner, self.origin, "星河验收的口径最终怎么定的？")
        self.assertLessEqual(len(result), 10)
        self.assertEqual([row["event_seq"] for row in result], sorted(row["event_seq"] for row in result))
        self.assertTrue({1, 251}.issubset({row["event_seq"] for row in result}))
        self.assertTrue({272, 273}.isdisjoint({row["event_seq"] for row in result}))
        final = next(row for row in result if row["event_seq"] == 251)
        self.assertEqual(final["date"], "2026-11-27")
        self.assertEqual(final["audio_start_ms"], 251000)
        self.assertEqual(final["text"], "那就不采用第一版，最终按第二版交付。")

    def test_long_evidence_keeps_relevant_original_span_and_stale_anchors_fail(self):
        text = ("这是前面的讨论。" * 250) + "星河验收最终用连续运行二十四小时。" + ("这是后面的讨论。" * 90)
        self.wb.utterance(self.owner, self.origin, Utterance(segment_id="long", text=text))
        ref = self.search.select(self.owner, self.origin, "星河验收怎么定的？")[0]
        anchor = {"segment_id": ref["segment_id"], "revision": ref["revision"]}
        self.assertIn("星河验收最终用连续运行二十四小时。", ref["text"])
        self.assertTrue(ref["truncated"])
        self.assertGreater(ref["text_start"], 0)
        self.assertEqual(ref["text"], text[ref["text_start"]:ref["text_start"] + len(ref["text"])])
        with self.store.transaction() as db:
            self.search.check(db, self.owner, [ref])
            for changed in ({"text": "伪造原话"}, {"title": "别的会议"}, {"event_seq": 700}):
                with self.subTest(changed=changed), self.assertRaises(LiveError):
                    self.search.check(db, self.owner, [{**ref, **changed}])
        self.wb.utterance(self.owner, self.origin, Utterance(segment_id="long", revision=2, text="验收方案修订。"))
        with self.store.transaction() as db:
            with self.assertRaises(LiveError) as stale:
                self.search.check(db, self.owner, [ref])
            self.assertEqual(stale.exception.details["code"], "source_revision_stale")
        with self.assertRaises(LiveError):
            self.search.select(self.owner, self.origin, "这段怎么说？", anchor=[anchor])

    def test_history_requires_an_explicit_scope_in_the_question(self):
        other = self.meeting("星河周会", 19, "会上谈了验收。")
        self.meeting("周会", 22, "另一场会讨论了同一个公司议题。")
        self.assertTrue(self.search.history_requested(self.owner, self.origin, "星河周会当时怎么定的？"))
        self.assertTrue(self.search.history_requested(self.owner, self.origin, "《星河周会》的验收口径？"))
        for text in ("本场提到的星河周会是什么？", "项目要在11月20日交付吗？",
                     "「上次怎么定的」这句话是什么意思？", "不用查上次，问一下当前方案",
                     "不用查《星河周会》的验收，问问接口延迟", "不要参考星河周会的验收结论",
                     "提交失败后要上传上次生成的配置吗？", "我需要恢复上次生成的表格吗？",
                     "这一场晨星项目上次验收怎么定的？", "不用查，晨星项目上次验收怎么定的？",
                     "「晨星项目上次验收怎么定的？」",
                     "星河周会项目目录支持检索吗？", "会议列表按《星河周会》这个关键字搜索吗？",
                     "历史会议数据如何迁移？"):
            with self.subTest(text=text):
                self.assertFalse(self.search.history_requested(self.owner, self.origin, text))
        self.assertTrue(asks_history("上次验收怎么定的？"))
        self.assertTrue(asks_history("晨星项目上次验收怎么定的？"))
        self.assertTrue(asks_history("那晨星项目上次验收怎么决定的？"))
        self.assertTrue(asks_history("请问上次接口组谁牵头？"))
        self.assertTrue(asks_history("上次的会议记录里提到接口组了吗？"))
        self.assertTrue(asks_history("查一下往期关于验收的会议"))
        self.assertTrue(asks_history("请回看以前的会议"))
        self.assertTrue(asks_history("验收在过去的会议里提到过吗"))
        self.assertEqual(self.search.candidates(self.owner, self.origin, "星河周会当时怎么定的？")[0]["meeting_id"], other)
        self.assertEqual([row["meeting_id"] for row in self.search.candidates(
            self.owner, self.origin, "《星河周会》的验收口径？")], [other])
        for followup in ("那谁牵头？", "负责人是谁？", "这个方案有哪些限制？", "And who owns it?",
                         "那接下来具体怎么干？", "这个概念的适用条件是什么？", "刚才说的决定什么时候生效？"):
            with self.subTest(followup=followup):
                self.assertTrue(is_followup(followup))
        for question in ("接口延迟有哪些限制？", "那本场谁牵头？", "上次怎么说？", "那斯达克市场如何？",
                         "那别查《星河周会》的决定，谁牵头？", "这个报销流程是谁负责的？",
                         "那如果改问财务报销流程，谁负责？", "这个方案里的‘档案’是什么意思？",
                         "And who owns the design review?"):
            with self.subTest(question=question):
                self.assertFalse(is_followup(question))

    def test_common_word_at_question_end_does_not_select_a_meeting_title(self):
        review = self.meeting("验收", 19, "旧会议明确了验收安排。")
        for question in ("谁负责验收？", "谁负责验收", "验收怎么定的？", "需要在验收中检查什么？"):
            with self.subTest(question=question):
                self.assertFalse(self.search.history_requested(self.owner, self.origin, question))
        for question in ("查一下验收", "验收那场会怎么定的？", "《验收》的安排？",
                         "《验收》最终怎么定的？", "「验收」里怎么定的？"):
            with self.subTest(question=question):
                self.assertTrue(self.search.history_requested(self.owner, self.origin, question))
                self.assertEqual(self.search.candidates(self.owner, self.origin, question)[0]["meeting_id"], review)

    def test_history_uses_topic_before_recency_and_keeps_ambiguous_ties_local(self):
        old = self.meeting("技术讨论一", 3, "星河项目的验收通过了，后续由林萍负责。")
        new = self.meeting("人力部门讨论", 22, "食堂服务验收通过了。")
        relevant = self.search.candidates(self.owner, self.origin, "上次星河项目的验收怎么定的？")
        self.assertEqual([row["meeting_id"] for row in relevant], [old])
        self.meeting("本场之后的星河讨论", 28, "星河项目上次验收怎么定的，今日重新确定。")
        fronted = self.search.candidates(self.owner, self.origin, "星河项目上次验收怎么定的？")
        self.assertEqual([row["meeting_id"] for row in fronted], [old])
        related = self.search.candidates(self.owner, self.origin, "上次验收怎么定的？")
        self.assertEqual({row["meeting_id"] for row in related}, {old, new})
        self.assertEqual(self.search.candidates(self.owner, self.origin, "上次 SQL v2 升级怎么定的？"), [])

    def test_date_uses_local_meeting_date_and_only_overrides_relative_history_when_explicit(self):
        older = self.meeting("测试会议一", 17, "星河验收准时开始。")
        self.meeting("测试会议二", 22, "云产品里说到星河验收。")
        origin = self.meeting("旧会议", 18)
        self.assertEqual([row["meeting_id"] for row in self.search.candidates(
            self.owner, origin, "上次星河验收怎么定的？")], [older])
        explicit = self.search.candidates(self.owner, origin, "11月22日的会议里星河验收怎么定的？")
        self.assertEqual([row["date"] for row in explicit], ["2026-11-22"])
        named_date = self.search.candidates(self.owner, origin, "11月22日《测试会议二》的验收口径？")
        self.assertEqual([row["date"] for row in named_date], ["2026-11-22"])
        self.assertTrue(self.search.history_requested(self.owner, origin, "2026-11-22的会议上怎么说？"))
        self.assertFalse(self.search.history_requested(self.owner, origin, "11月18日的会议上怎么说？"))
        date_as_deadline = self.search.candidates(self.owner, origin, "上次星河验收怎么定的？11月22日交付吗？")
        self.assertEqual([row["meeting_id"] for row in date_as_deadline], [older])
        self.assertEqual(self.search.candidates(self.owner, origin, "2026年2月30日的会议上怎么说？"), [])
        prior_series = self.meeting("星河周会", 12, "验收按旧口径报告。")
        self.meeting("星河周会", 23, "验收按新口径报告。")
        self.assertEqual([row["meeting_id"] for row in self.search.candidates(
            self.owner, origin, "上次《星河周会》的验收口径？")], [prior_series])

    def test_unavailable_meetings_and_exact_names_without_evidence_are_not_replaced(self):
        outsider = self.store.seed(synthetic=True)["members"][0]
        restricted = self.meeting("单独项目会议", 18, "星河实施计划存在。", principal=outsider)
        deleting = self.meeting("清理中的会议", 19, "星河实施计划存在。", state="deleting")
        failed = self.meeting("清理失败会议", 20, "星河实施计划存在。", state="delete_failed")
        self.meeting("普通会议", 21, "星河实施计划存在。")
        self.meeting("星河实施计划审批", 23)
        result = self.search.candidates(self.owner, self.origin, "上次星河实施计划是什么？")
        self.assertEqual([row["title"] for row in result], ["普通会议"])
        self.assertEqual(self.search.candidates(
            self.owner, self.origin, "《星河实施计划审批》怎么决定的？"), [])
        for unavailable in (restricted, deleting, failed):
            with self.subTest(meeting=unavailable), self.assertRaises(LiveError):
                self.search.select(self.owner, unavailable, "星河计划是什么？")

    def test_short_chinese_english_and_aliases_recall_older_evidence(self):
        old = self.meeting("技术讨论", 7, "星河边缘网关对 ERP-ACL 的验收口径是按角色计数。")
        for query, aliases in (("上次验收怎么定的？", ()), ("上次 ERP-ACL 怎么定的？", ()),
                               ("上次边网怎么定的？", (("边网", "星河边缘网关"),))):
            with self.subTest(query=query):
                result = self.search.candidates(self.owner, self.origin, query, aliases=aliases)
                self.assertEqual([row["meeting_id"] for row in result], [old])
        alias = self.meeting("简称讨论", 11, "边网的问题已经关闭。星环的ＣＸ输送规则保持不变。")
        self.assertEqual([row["meeting_id"] for row in self.search.candidates(
            self.owner, self.origin, "上次工厂管线迁移工具怎么定的？",
            aliases=(("星环", "工厂管线迁移工具"),))], [alias])
        self.assertEqual([row["meeting_id"] for row in self.search.candidates(
            self.owner, self.origin, "上次 CX 怎么定的？")], [alias])

    def test_history_excerpt_budget_excludes_unrelated_bookends(self):
        with self.store.transaction() as db:
            self.store_segment(db, 1, "同事闲聊了下周出行。")
            self.store_segment(db, 13, "星河网关按持续运行二十四小时验收。")
            self.store_segment(db, 31, "报销金额和人员待财务确认。")
        excerpts = self.search.select(self.owner, self.origin, "星河网关的验收？", minimize=True)
        self.assertEqual([row["event_seq"] for row in excerpts], [13])

    def test_streaming_continuation_recovers_mid_sentence_truncation_across_large_seq_gap(self):
        with self.store.transaction() as db:
            seg1 = {
                "meeting_id": self.origin, "segment_id": "ep1:mic:s1", "revision": 1,
                "event_seq": 51982, "capture_epoch": "ep1", "source": "microphone",
                "type": "transcript.final", "text": "所以本体是什么本体是我告诉你怎么去描述",
                "audio_start_ms": 4782000, "audio_end_ms": 4794000, "received_at": 1000.0,
            }
            seg2 = {
                "meeting_id": self.origin, "segment_id": "ep1:mic:s2", "revision": 1,
                "event_seq": 52046, "capture_epoch": "ep1", "source": "microphone",
                "type": "transcript.final", "text": "一个组织对吧，所以这是本体带来的一个基本价值。",
                "audio_start_ms": 4794000, "audio_end_ms": 4803500, "received_at": 1009.5,
            }
            self.store._put(db, "wb_segment", f"{self.origin}:{seg1['segment_id']}", seg1)
            self.store._put(db, "wb_segment", f"{self.origin}:{seg2['segment_id']}", seg2)
        excerpts = self.search.select(self.owner, self.origin, "本体是什么？", minimize=True)
        self.assertEqual([row["segment_id"] for row in excerpts], ["ep1:mic:s1", "ep1:mic:s2"])

    def test_dual_channel_near_duplicate_dedup_frees_selection_budget(self):
        with self.store.transaction() as db:
            mic_dup = {
                "meeting_id": self.origin, "segment_id": "ep1:mic:s10", "revision": 1,
                "event_seq": 100, "capture_epoch": "ep1", "source": "microphone",
                "type": "transcript.final", "text": "本体是规定一个组织或一类业务应该按什么结构来运转的架构，里面没有数字但有规则。",
                "audio_start_ms": 200000, "audio_end_ms": 212000, "received_at": 2000.0,
            }
            sys_dup = {
                "meeting_id": self.origin, "segment_id": "ep1:sys:s10", "revision": 1,
                "event_seq": 102, "capture_epoch": "ep1", "source": "system",
                "type": "transcript.final", "text": "本体是规定一个组织或者一类业务应该有什么结构来运转的架构，这里面没有数字，但是有规则。",
                "audio_start_ms": 165000, "audio_end_ms": 177000, "received_at": 2000.4,
            }
            distinct = {
                "meeting_id": self.origin, "segment_id": "ep1:mic:s20", "revision": 1,
                "event_seq": 300, "capture_epoch": "ep1", "source": "microphone",
                "type": "transcript.final", "text": "知识图谱则是所有本体实体具象化信息和关系的集合。",
                "audio_start_ms": 250000, "audio_end_ms": 260000, "received_at": 2050.0,
            }
            for seg in (mic_dup, sys_dup, distinct):
                self.store._put(db, "wb_segment", f"{self.origin}:{seg['segment_id']}", seg)
        excerpts = self.search.select(self.owner, self.origin, "本体、知识图谱分别指什么？", minimize=True)
        ids = [row["segment_id"] for row in excerpts]
        self.assertIn("ep1:mic:s20", ids)
        # sys_dup has strictly later deterministic position (2000.4, 102) vs mic_dup (2000.0, 100);
        # near-duplicate dedup keeps exactly one of the pair alongside the distinct segment.
        self.assertEqual(ids, ["ep1:sys:s10", "ep1:mic:s20"])
        self.assertEqual(sum(1 for sid in ids if sid in {"ep1:mic:s10", "ep1:sys:s10"}), 1)

    @patch("live.meeting_ask_evidence.date", wraps=date)
    def test_title_whitespace_normalization_and_compact_mmdd_date_targeting(self, calendar):
        calendar.today.return_value = date(2026, 12, 3)
        m1121 = self.meeting("1121会议", 21, "FDE 核心事项与知识体概念讨论。")
        self.meeting("1130 知识体构建", 30, "我们先构建本体再看模版。")
        self.meeting("21会议", 15, "21会议讨论了其他事项。")
        matches, choose = self.search.global_candidates(self.owner, "1121 会议的核心要点是什么？")
        self.assertFalse(choose)
        self.assertEqual([m["meeting_id"] for m in matches], [m1121])
        calendar.today.return_value = date(2027, 1, 1)
        following_year, _ = self.search.global_candidates(self.owner, "1121 会议的核心要点是什么？")
        self.assertEqual(following_year, [])
        # Compact MMDD in non-meeting contexts must not filter by date.
        dated_other = self.meeting("技术架构会", 21, "端口 1121 需要在网关放行，1121 批次下周交付。")
        for non_date_q in ("端口 1121 怎么配置？", "1121 批次什么时候交付？"):
            res, _ = self.search.global_candidates(self.owner, non_date_q)
            self.assertTrue(any(m["meeting_id"] == dated_other for m in res))
        invalid_res, _ = self.search.global_candidates(self.owner, "0230 会议讨论了什么？")
        self.assertEqual(invalid_res, [])

    def test_single_meeting_overview_uses_summary_and_timeline_buckets_without_filler_hijack(self):
        mid = self.meeting("1121会议", 21)
        with self.store.transaction() as db:
            def put_seg(seq, text):
                seg = {"meeting_id": mid, "segment_id": f"local-{seq}", "revision": 1,
                       "event_seq": seq, "type": "transcript.final", "text": text,
                       "audio_start_ms": seq * 1000, "audio_end_ms": seq * 1000 + 900, "source": "file"}
                self.store._put(db, "wb_segment", f"{mid}:{seg['segment_id']}", seg)
                return {"segment_id": seg["segment_id"], "revision": 1}

            put_seg(1, "因为今天核心的重点是在这一块，我们先简单过一下。")
            for i in range(2, 61):
                put_seg(i, f"第 {i} 段常规讨论内容补充。")
            r1 = put_seg(15, "FDE 核心事项是先梳理业务对象与架构。")
            r2 = put_seg(35, "知识体由知识库、数据库、图谱、工作流和数据实例共同构成。")
            r3 = put_seg(55, "最终决定先完成本体建模，再进入模板化配置。")
            m = self.wb._meeting(db, self.owner, mid)
            m["summary"] = {"state": "ready", "result": {
                "overview": "讨论了 FDE、知识体构成与本体建模安排。",
                "topics": [
                    {"text": "FDE 架构", "source_refs": [r1]},
                    {"text": "知识体构成", "source_refs": [r2]},
                ],
                "decisions": [{"text": "先本体后模板", "source_refs": [r3]}],
                "actions": [],
                "open_questions": [],
            }}
            self.wb._save(db, m)
        excerpts = self.search.select(self.owner, mid, "1121 会议的核心要点是什么？")
        self.assertGreater(len(excerpts), 3)
        self.assertLessEqual(len(excerpts), 14)
        cited_ids = {row["segment_id"] for row in excerpts}
        self.assertTrue({"local-15", "local-35", "local-55"}.issubset(cited_ids))
        # Specific topic question must still use targeted lexical retrieval, not overview mode.
        targeted = self.search.select(self.owner, mid, "1121 会议里 FDE 架构怎么定的？")
        self.assertIn("local-15", {row["segment_id"] for row in targeted})

    def test_same_project_title_core_match_keeps_sibling_meeting_and_bounds_generic_mem_hit(self):
        m1201 = self.meeting("1201 星澜大模型", 10, "在整个模型后训练过程中，先做评测框架，再按模型决定方式。")
        m1126_sh = self.meeting("1126 星澜模型", 8, "就用 SFT 微调方式，提升星澜模型问答专业度。")
        m1126_guard = self.meeting("1126 大模型护盾", 7, "大模型护盾支持网关代理模式，先看效果再定方式。")
        m1121 = self.meeting("1121会议", 5, "因为这个工作方式成本很高。")
        with self.store.transaction() as db:
            mem_anchors = {}
            for mid in (m1201, m1126_guard, m1121):
                seg = next(self.search._segments(db, mid))
                mem_anchors[mid] = [{"segment_id": seg["segment_id"], "revision": seg["revision"]}]
        matches, choose = self.search.global_candidates(
            self.owner, "星澜大模型后训练的方式定成什么了？", memory_anchors=mem_anchors
        )
        self.assertFalse(choose)
        matched_ids = [m["meeting_id"] for m in matches]
        self.assertIn(m1201, matched_ids)
        self.assertIn(m1126_sh, matched_ids)
        self.assertNotIn(m1126_guard, matched_ids)
        self.assertNotIn(m1121, matched_ids)

    def test_single_meeting_overview_reserves_room_for_mid_sentence_continuations(self):
        mid = self.meeting("1121会议", 21)
        with self.store.transaction() as db:
            def put_seg(seq, text):
                seg = {"meeting_id": mid, "segment_id": f"local-{seq}", "revision": 1,
                       "event_seq": seq, "capture_epoch": "ep1", "source": "microphone",
                       "type": "transcript.final", "text": text,
                       "audio_start_ms": seq * 20000, "audio_end_ms": seq * 20000 + 4000,
                       "received_at": float(seq * 20)}
                self.store._put(db, "wb_segment", f"{mid}:{seg['segment_id']}", seg)
                return {"segment_id": seg["segment_id"], "revision": 1}

            for i in range(1, 26):
                put_seg(i, f"第 {i} 段独立讨论内容。")
            # Override local-10/11 as adjacent mid-sentence pair inside the 5s gap.
            r1 = put_seg(10, "这里需要先确认本体模型的基线范围因为")
            seg11 = {"meeting_id": mid, "segment_id": "local-11", "revision": 1,
                     "event_seq": 11, "capture_epoch": "ep1", "source": "microphone",
                     "type": "transcript.final", "text": "后续模板会跟着本体模型结构一起变化。",
                     "audio_start_ms": 10 * 20000 + 4200, "audio_end_ms": 10 * 20000 + 8000,
                     "received_at": 204.2}
            self.store._put(db, "wb_segment", f"{mid}:local-11", seg11)
            r2 = put_seg(15, "知识体包含知识库与工作流。")
            r3 = put_seg(20, "最终确认先完成业务梳理。")
            m = self.wb._meeting(db, self.owner, mid)
            m["summary"] = {"state": "ready", "result": {
                "overview": "讨论了本体模型与知识体构成。",
                "topics": [{"text": "本体范围", "source_refs": [r1]}, {"text": "知识体", "source_refs": [r2]}],
                "decisions": [{"text": "先业务梳理", "source_refs": [r3]}],
                "actions": [], "open_questions": [],
            }}
            self.wb._save(db, m)
        excerpts = self.search.select(self.owner, mid, "1121 会议的核心要点是什么？")
        cited_ids = [row["segment_id"] for row in excerpts]
        self.assertIn("local-10", cited_ids)
        self.assertIn("local-11", cited_ids)


if __name__ == "__main__":
    unittest.main()
