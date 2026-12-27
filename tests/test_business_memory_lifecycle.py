import json
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from live.business_memory import BusinessMemory, LearnedMemory
from live.store import LiveError, LiveStore
from live.workbench_contracts import has_consent_receipt


RECIPIENT = "model-a"
TEXT = "北区项目讨论验收，预计完成 200 条。"
OLD_RULE = "北区项目验收只计有效样本数"
NEW_RULE = "北区项目验收改为总样本数"


def when(day):
    return datetime.fromisoformat(day + "T10:00:00").timestamp()


class BusinessMemoryTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = LiveStore(Path(folder.name) / "memory.sqlite3")
        self.project = self.store.seed(fixture=True)["project_id"]
        self.owner = self.store.authenticate("fixture-owner-0")
        self.agent = self.store.authenticate("fixture-agent-3")
        self.member = self.store.authenticate("fixture-member-1")
        self.memory = BusinessMemory(SimpleNamespace(
            store=self.store,
            capabilities={"model_enabled": True},
            meeting_model_allowed=lambda _db, m: (has_consent_receipt(m)
                and m["permissions"]["model"] and m["permissions"]["model_recipient"] == RECIPIENT),
            _summary_revisions=lambda _db, _meeting_id: [],
        ))
        self.memory.configure(self.owner, RECIPIENT, True, realtime=True, history=True)

    def meeting(self, mid, day, *segments, state="ended", allowed=True):
        meeting = {"id": mid, "project_id": self.project, "title": mid, "state": state, "data_scope": "synthetic",
                   "created_at": when(day), "ended_at": when(day) + 120 if state == "ended" else None,
                   "permissions": {"model": allowed, "updated_at": 1, "model_recipient": RECIPIENT,
                                   "example_consent_version": 1}}
        with self.store.transaction() as db:
            self.store._put(db, "wb_meeting", mid, meeting)
            for sequence, text in enumerate(segments, 1):
                sid = str(sequence)
                self.store._put(db, "wb_segment", mid + ":" + sid,
                                {"segment_id": sid, "revision": 1, "event_seq": sequence,
                                 "type": "transcript.final", "text": text, "occurred_at": str(sequence)})
        return meeting

    def entry(self, text=OLD_RULE, quote=None, **changes):
        return LearnedMemory.model_validate({
            "kind": "rule", "subject": "北区项目", "key": "验收", "text": text, "aliases": ["NRT"],
            "confidence": "explicit", "change": "new", "sources": [{"id": 1, "quote": quote or text}], **changes,
        })

    def manual(self, **changes):
        return self.memory.edit(self.owner, {
            "kind": "rule", "subject": "北区项目", "key": "验收", "text": OLD_RULE, "aliases": ["NRT"],
            "effective_on": "2026-08-01", **changes,
        })

    def learn(self, mid, *entries):
        self.memory.backfill(self.owner, RECIPIENT, [mid])
        work = self.memory.claim(self.agent, RECIPIENT)
        self.assertEqual(work["meeting_id"], mid)
        self.memory.check_work(self.agent, work, RECIPIENT, dispatch=True)
        self.assertTrue(self.memory.finish(self.agent, work, RECIPIENT, entries=entries))

    def entries(self):
        return self.memory.settings(self.owner, RECIPIENT)["entries"]

    def matches(self, meeting, text=TEXT, detection=False):
        return self.memory.match(self.agent, meeting, [text], RECIPIENT, detection=detection)

    def recheck(self, meeting, selection):
        with self.store.transaction() as db:
            self.memory.check_match(db, self.agent, meeting, selection, RECIPIENT)

    def test_history_consent_scans_bounded_pages_and_enqueues_late_final(self):
        for number in range(65):
            self.meeting(f"old-{number:02}", "2026-08-01", OLD_RULE)
        late = self.meeting("late", "2026-08-01")
        self.memory.exclude(self.owner, "old-63", True)
        self.assertIsNone(self.memory.claim(self.agent, RECIPIENT))
        self.memory.configure(self.owner, RECIPIENT, True, learn_completed=True)
        self.assertIsNone(self.memory.claim(self.agent, RECIPIENT))
        first = self.memory.settings(self.owner, RECIPIENT)
        self.assertTrue(first["scanning_history"])
        self.assertLessEqual(sum(source["status"] == "queued" for source in first["sources"]), 24)
        self.memory = BusinessMemory(self.memory.wb)
        self.memory.claim(self.agent, RECIPIENT)
        self.memory.claim(self.agent, RECIPIENT)
        done = self.memory.settings(self.owner, RECIPIENT)
        self.assertFalse(done["scanning_history"])
        self.assertEqual(sum(source["status"] == "queued" for source in done["sources"]), 64)
        self.meeting("late", "2026-08-01", OLD_RULE)
        with self.store.transaction() as db:
            self.memory.schedule(db, late)
        sources = self.memory.settings(self.owner, RECIPIENT)["sources"]
        self.assertEqual(next(source for source in sources if source["meeting_id"] == "late")["status"], "queued")

    def test_master_reenable_without_history_consent_does_not_restart_legacy_scan(self):
        self.meeting("old-history", "2026-08-01", OLD_RULE)
        self.memory.configure(self.owner, RECIPIENT, True, learn_completed=True)
        self.memory.configure(self.owner, RECIPIENT, False)
        settings = self.memory.configure(self.owner, RECIPIENT, True, learn_future=True)
        self.assertFalse(settings["learn_completed"])
        self.assertFalse(settings["scanning_history"])
        self.assertIsNone(self.memory.claim(self.agent, RECIPIENT))
        self.memory.backfill(self.owner, RECIPIENT, ["old-history"])
        self.assertEqual(self.memory.claim(self.agent, RECIPIENT)["meeting_id"], "old-history")

    def test_progress_uses_committed_batches_and_separates_running_queued_and_skipped(self):
        from unittest.mock import patch

        learning = self.meeting("learning", "2026-08-01", OLD_RULE, NEW_RULE)
        self.meeting("queued", "2026-08-02", OLD_RULE)
        self.meeting("skipped", "2026-08-03")
        self.meeting("excluded", "2026-08-04", NEW_RULE)
        with self.store.transaction() as db:
            self.store._put(db, "wb_meeting", "learning", {**learning, "title": "合成验收讨论"})
        self.memory.backfill(self.owner, RECIPIENT, ["learning", "queued", "excluded"])
        self.memory.exclude(self.owner, "excluded", True)

        def progress():
            return {job["meeting_id"]: job for job in self.memory.settings(self.owner, RECIPIENT)["sources"]}

        with patch("live.business_memory._MAX_BATCH_SEGMENTS", 1):
            first = self.memory.claim(self.agent, RECIPIENT)
            self.memory.check_work(self.agent, first, RECIPIENT, dispatch=True)
            jobs = progress()
            self.assertEqual([job["title"] for job in jobs.values() if job["status"] == "running"], ["合成验收讨论"])
            self.assertEqual([job["meeting_id"] for job in jobs.values() if job["status"] == "queued"], ["queued"])
            self.assertEqual(jobs["skipped"]["status"], "skipped")
            self.assertEqual((jobs["learning"]["processed"], jobs["learning"]["total"]), (0, 2))
            self.assertTrue(self.memory.finish(self.agent, first, RECIPIENT, entries=[]))
            second = self.memory.claim(self.agent, RECIPIENT)

        jobs = progress()
        self.assertEqual((jobs["learning"]["status"], jobs["learning"]["processed"], jobs["learning"]["total"]),
                         ("running", 1, 2))
        self.assertFalse(self.memory.finish(self.agent, second, RECIPIENT, error="request_failed"))
        self.assertEqual(progress()["learning"]["status"], "failed")
        # A legacy, scope-less bulk action cannot replay a failed generation.
        # The completed cursor and failure are still available to the owner.
        with self.assertRaisesRegex(LiveError, "确认重发"):
            self.memory.backfill(self.owner, RECIPIENT, ["learning"])
        parked = progress()["learning"]
        self.assertEqual((parked["status"], parked["processed"], parked["total"], parked["error"]),
                         ("failed", 1, 2, "request_failed"))

    def test_declining_automatic_learning_never_uses_ordinary_model_permission(self):
        self.memory.configure(self.owner, RECIPIENT, True, learn_completed=False)
        meeting = self.meeting("source", "2026-08-01", OLD_RULE)
        with self.store.transaction() as db:
            meeting["ended_at"] = time.time() + 1
            self.store._put(db, "wb_meeting", meeting["id"], meeting)
            self.memory.schedule(db, meeting)
        self.assertIsNone(self.memory.claim(self.agent, RECIPIENT))
        self.memory.backfill(self.owner, RECIPIENT, [meeting["id"]])
        self.assertEqual(self.memory.claim(self.agent, RECIPIENT)["meeting_id"], meeting["id"])

    def test_reader_keeps_competing_claims_in_meeting_details_only(self):
        self.meeting("first", "2026-08-01", OLD_RULE)
        self.learn("first", self.entry())
        self.meeting("second", "2026-08-02", NEW_RULE)
        self.learn("second", self.entry(text=NEW_RULE))
        overview = self.memory.settings(self.owner, RECIPIENT)["overview"]
        self.assertEqual(overview["paragraphs"], [])
        self.assertEqual({meeting["meeting_id"]: meeting["count"] for meeting in overview["meetings"]},
                         {"first": 1, "second": 1})
        self.assertEqual({entry["status"] for entry in self.entries()}, {"conflict"})

    def test_previous_trial_memory_is_preview_only_and_exclusion_removes_it(self):
        mid = "previous-trial"
        term = "北区项目的 NRT 指去重后的有效样本。"
        self.meeting(mid, "2026-08-01", term)
        self.learn(mid, self.entry(text=term, kind="term", key="有效样本"))
        saved, = self.entries()
        meeting = self.meeting("new", "2026-08-02", state="active")
        query = "北区项目的 NRT 有效样本是什么？"
        self.assertTrue(self.matches(meeting, text=query))
        with self.store.transaction() as db:
            key = self.project + ":" + saved["id"]
            entry = self.store._get(db, "wb_business_memory_entry", key)
            entry["groups"][0]["learning_revision"] = 2
            entry["groups"][0].pop("dependencies")
            self.store._put(db, "wb_business_memory_entry", key, entry)
            self.assertEqual(self.memory.ask_aliases(
                db, self.project, RECIPIENT, None, lambda _: True, "NRT 是什么"), [])
        self.assertFalse(self.matches(meeting, text=query))
        previous = self.memory.settings(self.owner, RECIPIENT)
        self.assertTrue(previous["entries"][0]["previous_learning"])
        self.assertIn("上次整理", previous["overview"]["topics"][0]["claims"][0]["scope_label"])
        self.memory.exclude(self.owner, mid, True)
        self.assertEqual(self.memory.settings(self.owner, RECIPIENT)["overview"]["topics"], [])

    def test_reader_stops_using_legacy_learned_items_until_an_explicit_relearn(self):
        mid = "old"
        self.meeting(mid, "2026-08-01", OLD_RULE)
        self.learn(mid, self.entry())
        saved, = self.entries()
        manual = self.manual(key="手动记录")
        with self.store.transaction() as db:
            key = self.project + ":" + mid
            job = self.store._get(db, "wb_business_memory_job", key)
            job.pop("learning_revision")
            self.store._put(db, "wb_business_memory_job", key, job)
            key = self.project + ":" + saved["id"]
            entry = self.store._get(db, "wb_business_memory_entry", key)
            entry["groups"][0].pop("learning_revision")
            self.store._put(db, "wb_business_memory_entry", key, entry)
        previous = self.memory.settings(self.owner, RECIPIENT)
        self.assertEqual([item["scope_label"] for item in previous["overview"]["paragraphs"]], ["北区项目 · 手动记录"])
        self.assertTrue(previous["sources"][0]["can_relearn"])
        self.assertIsNone(self.memory.claim(self.agent, RECIPIENT))

        self.memory.backfill(self.owner, RECIPIENT, [mid])
        work = self.memory.claim(self.agent, RECIPIENT)
        self.assertEqual(work["cursor"], 0)
        self.memory.check_work(self.agent, work, RECIPIENT, dispatch=True)
        self.assertTrue(self.memory.finish(self.agent, work, RECIPIENT, entries=[self.entry()]))
        after = self.memory.settings(self.owner, RECIPIENT)
        self.assertFalse(after["sources"][0]["can_relearn"])
        self.assertEqual({entry["id"]: entry["status"] for entry in after["entries"]},
                         {saved["id"]: "ready", manual["id"]: "ready"})
        self.assertEqual(len(after["overview"]["paragraphs"]), 2)

    def test_learning_never_uses_an_explicitly_local_scope_across_meetings(self):
        quote = "北区项目本次演示的验收只计有效样本数"
        self.meeting("demo", "2026-08-02", quote)
        self.learn("demo", self.entry(quote, scope="本次演示"))
        entry, = self.entries()
        self.assertEqual((entry["status"], entry["meeting_id"]), ("ready", "demo"))
        self.assertIn("仅限 demo", self.memory.settings(self.owner, RECIPIENT)["overview"]["paragraphs"][0]["scope_label"])
        live = self.meeting("live", "2026-08-03", state="active")
        self.assertEqual(self.matches(live, quote), {})

    def test_late_final_preserves_committed_cursor_and_parked_dispatch_after_restart(self):
        from unittest.mock import patch

        meeting = self.meeting("source", "2026-08-01", OLD_RULE, NEW_RULE)
        self.memory.backfill(self.owner, RECIPIENT, [meeting["id"]])
        with patch("live.business_memory._MAX_BATCH_SEGMENTS", 1):
            first = self.memory.claim(self.agent, RECIPIENT)
            self.memory.check_work(self.agent, first, RECIPIENT, dispatch=True)
            self.assertTrue(self.memory.finish(self.agent, first, RECIPIENT, entries=[self.entry()]))
            second = self.memory.claim(self.agent, RECIPIENT)
        self.assertEqual(second["cursor"], 1)
        self.memory.check_work(self.agent, second, RECIPIENT, dispatch=True)
        with self.store.transaction() as db:
            revised = {"segment_id": "2", "revision": 2, "event_seq": 3, "type": "transcript.final",
                       "text": NEW_RULE, "occurred_at": "3"}
            self.store._put(db, "wb_segment", "source:2", revised)
            meeting["transcript_revision_epoch"] = 1
            self.store._put(db, "wb_meeting", "source", meeting)
            self.memory.invalidate_source(db, meeting, segment_id="2")
            self.memory.recover(db)
        self.assertEqual(self.memory.settings(self.owner, RECIPIENT)["sources"][0]["error"], "outcome_unknown")
        self.assertIsNone(self.memory.claim(self.agent, RECIPIENT))
        self.assertFalse(self.memory.finish(self.agent, second, RECIPIENT, entries=[]))
        # The earlier batch also saw segment 2 as context. It cannot continue
        # supporting the entry while that input is being rechecked.
        self.assertEqual(self.entries()[0]["status"], "unavailable")
        with self.assertRaisesRegex(LiveError, "确认重发"):
            self.memory.backfill(self.owner, RECIPIENT, [meeting["id"]])
        self.assertIsNone(self.memory.claim(self.agent, RECIPIENT))
        with self.store.read_transaction() as db:
            parked = self.memory._read(db, "wb_business_memory_job", self.project + ":" + meeting["id"])
            self.assertEqual((parked["cursor"], parked["error"]), (1, "outcome_unknown"))

    def test_recovery_requeues_a_claim_that_never_dispatched(self):
        meeting = self.meeting("source", "2026-08-01", OLD_RULE)
        self.memory.backfill(self.owner, RECIPIENT, [meeting["id"]])
        claimed = self.memory.claim(self.agent, RECIPIENT)
        self.assertFalse(claimed["dispatched"])
        with self.store.transaction() as db:
            self.memory.recover(db)
        source, = self.memory.settings(self.owner, RECIPIENT)["sources"]
        self.assertEqual((source["status"], source["error"]), ("queued", None))
        resumed = self.memory.claim(self.agent, RECIPIENT)
        self.assertIsNotNone(resumed)
        self.assertNotEqual(resumed["lease"], claimed["lease"])

    def test_read_page_keeps_future_memory_in_details_and_drops_excluded_sole_source(self):
        self.meeting("basis", "2026-08-01", OLD_RULE)
        self.learn("basis", self.entry())
        manual = self.manual(key="将来规则", effective_on="2099-01-01")
        view = self.memory.settings(self.owner, RECIPIENT)["overview"]
        self.assertEqual(view["meetings"][0]["count"], 1)
        self.assertEqual([item["text"] for item in view["paragraphs"]], [OLD_RULE])
        upcoming = next(entry for entry in self.entries() if entry["id"] == manual["id"])
        self.assertEqual((upcoming["status"], upcoming["qualified"]), ("pending", True))
        self.memory.exclude(self.owner, "basis", True)
        self.assertEqual(self.memory.settings(self.owner, RECIPIENT)["overview"]["meetings"], [])

    def test_same_meeting_and_reimport_are_not_independent_evidence(self):
        self.meeting("source", "2026-08-01", OLD_RULE)
        inferred = self.entry(confidence="inferred")
        self.learn("source", inferred, inferred)
        self.memory.backfill(self.owner, RECIPIENT, ["source"])
        self.assertIsNone(self.memory.claim(self.agent, RECIPIENT))
        self.meeting("duplicate", "2026-08-02", OLD_RULE)
        self.learn("duplicate", self.entry(quote="项目验收只计有效样本数", confidence="inferred"))
        entry, = self.entries()
        self.assertEqual(entry["status"], "pending")
        self.assertEqual([source["meeting_id"] for source in entry["sources"]], ["source"])

        second_statement = "北区项目的验收指标还是以有效样本数为准。"
        self.meeting("corroboration", "2026-08-03", second_statement)
        self.learn("corroboration", self.entry(quote=second_statement, confidence="inferred"))
        live = self.meeting("live", "2026-08-04", state="active")
        selection = self.matches(live)
        self.assertEqual(selection["entries"][0]["text"], OLD_RULE)
        self.assertEqual(len(selection["history_references"]), 2)
        self.recheck(live, selection)
        self.assertEqual(self.matches(live, detection=True), {})
        self.memory.exclude(self.owner, "source", True)
        self.assertEqual(self.entries()[0]["status"], "pending")
        self.assertEqual(self.matches(live), {})
        with self.assertRaises(LiveError):
            self.recheck(live, selection)

    def test_known_recordings_keep_independent_support_even_with_identical_words(self):
        for mid, digest in (("first", "a" * 64), ("duplicate", "a" * 64), ("second", "b" * 64)):
            meeting = self.meeting(mid, "2026-08-01", OLD_RULE)
            with self.store.transaction() as db:
                self.store._put(db, "wb_meeting", mid, {**meeting, "audio_import": {"audio_digest": digest}})
            self.learn(mid, self.entry(confidence="inferred"))
            self.assertEqual(self.entries()[0]["status"], "ready" if mid == "second" else "pending")
        self.memory.exclude(self.owner, "first", True)
        self.assertEqual(self.entries()[0]["status"], "ready")
        self.memory.exclude(self.owner, "second", True)
        self.assertEqual(self.entries()[0]["status"], "pending")

    def test_corrected_early_utterance_keeps_the_discussion_on_each_side(self):
        texts = ["先讨论北区验收。", "暂用初稿。", "下一句交代适用范围。", *["讨论另一项议题。"] * 30]
        meeting = self.meeting("discussion", "2026-08-01", *texts)
        self.memory.backfill(self.owner, RECIPIENT, [meeting["id"]])
        while work := self.memory.claim(self.agent, RECIPIENT):
            self.memory.check_work(self.agent, work, RECIPIENT, dispatch=True)
            self.assertTrue(self.memory.finish(self.agent, work, RECIPIENT, entries=[]))
        with self.store.transaction() as db:
            key = "discussion:2"
            previous = self.store._get(db, "wb_segment", key)
            self.store._put(db, "wb_segment", key, {**previous, "revision": 2,
                            "event_seq": 40, "transcript_order": 2, "text": "改用签字稿。"})
            self.memory.invalidate_segments(db, meeting, {"2": 1})
            job_key = self.project + ":discussion"
            job = self.store._get(db, "wb_business_memory_job", job_key)
            self.store._put(db, "wb_business_memory_job", job_key, {**job, "after": 0})
        work = self.memory.claim(self.agent, RECIPIENT)
        self.assertEqual([segment["text"] for segment in work["segments"]], ["改用签字稿。"])
        self.assertEqual([segment["text"] for segment in work["before"]], texts[:1])
        self.assertEqual(work["after"][0]["text"], texts[2])

    def test_explicit_dated_change_preserves_old_scope_without_reviving_after_deletion(self):
        self.meeting("initial", "2026-08-01", OLD_RULE)
        self.learn("initial", self.entry())
        quote = "9 月 1 日起，北区项目验收改为总样本数"
        self.meeting("new-policy", "2026-08-04", quote)
        self.learn("new-policy", self.entry(text=NEW_RULE, quote=quote,
                                          change="replace", effective_on="2026-09-01"))
        self.meeting("late-import", "2026-08-02", "明确说过，" + OLD_RULE)
        self.learn("late-import", self.entry(quote="明确说过，" + OLD_RULE))
        old_question = self.meeting("historical-query", "2026-08-28")
        after_change = self.meeting("new-query", "2026-09-03")
        self.assertEqual(self.matches(old_question)["entries"][0]["text"], OLD_RULE)
        self.assertEqual(self.matches(after_change)["entries"][0]["text"], NEW_RULE)
        with self.store.transaction() as db:
            self.memory.forget_meeting(db, "new-policy", self.project)
            data = " ".join(row[0] for row in db.execute(
                "SELECT data FROM records WHERE kind LIKE 'wb_business_memory_%'"))
        self.assertNotIn(NEW_RULE, data)
        self.assertEqual(self.matches(old_question)["entries"][0]["text"], OLD_RULE)
        self.assertEqual(self.matches(after_change), {})

    def test_pinned_conflict_and_ambiguous_alias_avoid_automatic_claim(self):
        pinned = self.manual(pinned=True)
        self.meeting("source", "2026-08-03", NEW_RULE)
        self.learn("source", self.entry(NEW_RULE, change="replace"))
        live = self.meeting("live", "2026-09-04", state="active")
        conflict = self.matches(live)
        self.assertEqual(conflict["entries"], [])
        self.assertIn(pinned["id"], {entry["id"] for entry in conflict["conflicts"]})
        self.assertTrue(all(set(item) == {"id", "version"} for item in conflict["conflicts"]))
        self.manual(subject="南区项目", text="南区项目验收要查计划表")
        self.assertEqual(self.matches(live, "NRT 的验收"), {})
        self.assertEqual(self.matches(live, "南区项目目前验收")["entries"][0]["subject"], "南区项目")

    def test_excluded_revised_and_recipient_changed_sources_cannot_leave(self):
        source = self.meeting("source", "2026-08-01", OLD_RULE)
        self.learn("source", self.entry())
        live = self.meeting("live", "2026-09-04", state="active")
        selection = self.matches(live)
        self.recheck(live, selection)
        self.assertEqual(self.memory.match(self.agent, live, TEXT, "other-model"), {})
        self.memory.configure(self.owner, RECIPIENT, True, realtime=True, history=False)
        with self.assertRaises(LiveError):
            self.recheck(live, selection)
        self.assertEqual(self.matches(live)["history_references"], [])
        selection = self.matches(live)
        with self.store.transaction() as db:
            source["permissions"] = {"model": False, "updated_at": 2}
            self.store._put(db, "wb_meeting", source["id"], source)
            self.memory.invalidate_source(db, source)
        self.assertEqual(self.matches(live), {})
        self.assertEqual(self.entries()[0]["text"], "")
        with self.assertRaises(LiveError):
            self.recheck(live, selection)

    def test_correcting_a_learned_entry_preserves_its_source_dependency(self):
        self.meeting("source", "2026-08-01", OLD_RULE)
        self.learn("source", self.entry())
        original, = self.entries()
        form = {key: original[key] for key in ("kind", "subject", "key", "text", "aliases", "effective_on", "scope", "pinned")}
        unchanged = self.memory.edit(self.owner, form, original["id"])
        self.assertEqual(unchanged["version"], original["version"])
        adjusted = self.memory.edit(self.owner, {**form, "scope": "本批"}, original["id"])
        self.assertEqual(adjusted["origin"], "corrected")
        live = self.meeting("live", "2026-09-04", state="active")
        self.assertEqual(self.matches(live, TEXT + " 本批")["entries"][0]["scope"], "本批")
        self.assertEqual(self.entries()[0]["sources"][0]["meeting_id"], "source")
        self.memory.exclude(self.owner, "source", True)
        self.assertEqual(self.matches(live, TEXT + " 本批"), {})
        self.assertEqual(self.entries()[0]["text"], "")

    def test_forgotten_correction_can_be_explicitly_relearned(self):
        self.meeting("source", "2026-08-01", OLD_RULE)
        self.learn("source", self.entry())
        original, = self.entries()
        self.memory.edit(self.owner, {"kind": original["kind"], "subject": original["subject"],
            "key": original["key"], "text": original["text"], "scope": "本批"}, original["id"])
        self.memory.action(self.owner, original["id"], "forget")
        forgotten, = self.entries()
        self.assertEqual((forgotten["status"], forgotten["text"], forgotten["sources"]), ("forgotten", "", []))
        self.memory.action(self.owner, original["id"], "remember")
        self.assertEqual(self.entries(), [])

    def test_detection_requires_independent_explicit_support_or_pinned_scoped_teaching(self):
        self.meeting("decided", "2026-08-01", OLD_RULE)
        self.learn("decided", self.entry())
        after = self.meeting("historic-question", "2026-08-02")
        self.assertEqual(self.matches(after)["entries"][0]["text"], OLD_RULE)
        self.assertEqual(self.matches(after, detection=True), {})
        second = "北区项目正式明确，验收只计有效样本数。"
        self.meeting("reaffirmed", "2026-08-02", second)
        self.learn("reaffirmed", self.entry(quote=second))
        self.manual(subject="南区项目", key="脱敏", text="南区项目要用手册所列方法脱敏",
                    pinned=True, scope="对外演示")
        live = self.meeting("live", "2026-09-04", state="active")
        detected = self.matches(live, detection=True)
        self.assertEqual(detected["entries"][0]["text"], OLD_RULE)
        self.assertEqual(detected["history_references"], [])
        with self.store.transaction() as db:
            self.memory.check_match(db, self.agent, live, detected, RECIPIENT, detection=True)
        self.assertEqual(self.matches(live, "南区项目要如何脱敏", detection=True), {})
        scoped = self.matches(live, "南区项目对外演示要如何脱敏", detection=True)
        self.assertEqual(scoped["entries"][0]["origin"], "manual")
        self.memory.exclude(self.owner, "reaffirmed", True)
        self.assertEqual(self.matches(live, detection=True), {})
        with self.store.transaction() as db, self.assertRaises(LiveError):
            self.memory.check_match(db, self.agent, live, detected, RECIPIENT, detection=True)

    def test_reauthorizing_excluded_source_queues_a_new_grant(self):
        self.meeting("source", "2026-08-01", OLD_RULE)
        self.learn("source", self.entry())
        self.memory.exclude(self.owner, "source", True)
        self.memory.exclude(self.owner, "source", False)
        self.learn("source", self.entry())
        self.assertEqual([entry["status"] for entry in self.entries()], ["ready", "unavailable"])

    def test_new_recipient_cannot_use_prior_grant_before_new_learning_commits(self):
        self.meeting("source", "2026-08-01", OLD_RULE)
        self.learn("source", self.entry())
        other = "new-recipient"
        self.memory.configure(self.owner, other, True, realtime=True)
        self.memory.backfill(self.owner, other, ["source"])
        live = self.meeting("live", "2026-09-04")
        self.assertEqual(self.memory.match(self.agent, live, TEXT, other), {})
        work = self.memory.claim(self.agent, other)
        self.memory.check_work(self.agent, work, other, dispatch=True)
        self.assertTrue(self.memory.finish(self.agent, work, other, entries=[self.entry()]))
        self.assertEqual(self.memory.match(self.agent, live, TEXT, other)["entries"][0]["text"], OLD_RULE)

    def test_topic_only_wrong_project_and_negated_claim_cannot_automatically_activate(self):
        irrelevant = "北区项目的验收会议时间安排在下午，参加者带上门禁卡。"
        different = "南区项目验收只计有效样本数"
        negated = "北区项目验收不计有效样本数"
        for idx, quote in enumerate((irrelevant, different, negated), 1):
            mid = f"source-{idx}"
            self.meeting(mid, f"2026-08-0{idx}", quote, "北区项目讨论已完成")
            self.learn(mid, self.entry(quote=quote))
        self.assertEqual(self.entries()[0]["status"], "pending")
        live = self.meeting("live", "2026-09-04", state="active")
        self.assertEqual(self.matches(live), {})

    def test_exclusion_drops_only_aliases_derived_from_excluded_quotes(self):
        first = "北区项目（SECRETNAME）验收只计有效样本数"
        second = "北区项目（NRT）验收只计有效样本数"
        self.meeting("first", "2026-08-01", first)
        self.meeting("second", "2026-08-04", second)
        self.learn("first", self.entry(quote=first, aliases=["SECRETNAME", "UNSUPPORTEDALIAS"]))
        self.learn("second", self.entry(quote=second))
        live = self.meeting("live", "2026-09-04", state="active")
        self.assertTrue(self.matches(live, "SECRETNAME 验收"))
        self.assertEqual(self.matches(live, "UNSUPPORTEDALIAS 验收"), {})
        self.memory.exclude(self.owner, "first", True)
        self.assertEqual(self.matches(live, "SECRETNAME 验收"), {})
        self.assertEqual(self.matches(live, "NRT 验收")["entries"][0]["aliases"], ["NRT"])
        with self.store.transaction() as db:
            self.assertNotIn("SECRETNAME", " ".join(row[0] for row in db.execute(
                "SELECT data FROM records WHERE kind LIKE 'wb_business_memory_%'")))

    def test_distinct_comparators_do_not_merge_and_invented_dates_are_rejected(self):
        over = "北区项目验收要求有效样本数≥100"
        under = "北区项目验收要求有效样本数≤100"
        self.meeting("over", "2026-08-01", over)
        self.meeting("under", "2026-08-02", under)
        fake_date = "9 月 1 日起，北区项目验收改为总样本数"
        self.meeting("dated", "2026-08-03", fake_date)
        self.learn("over", self.entry(over))
        self.learn("under", self.entry(under))
        self.learn("dated", self.entry(NEW_RULE, quote=fake_date,
                                      change="replace", effective_on="2026-09-02"))
        self.assertEqual(len(self.entries()), 2)
        live = self.meeting("live", "2026-09-04", state="active")
        self.assertEqual(self.matches(live)["entries"], [])
        self.assertEqual(len(self.matches(live)["conflicts"]), 2)

    def test_active_meeting_requeues_predispatch_but_recovery_does_not_resend(self):
        self.meeting("source", "2026-08-01", OLD_RULE)
        self.memory.backfill(self.owner, RECIPIENT, ["source"])
        work = self.memory.claim(self.agent, RECIPIENT)
        self.memory.check_work(self.agent, work, RECIPIENT)
        live = self.meeting("live", "2026-09-04", state="active")
        with self.assertRaises(LiveError):
            self.memory.check_work(self.agent, work, RECIPIENT, dispatch=True)
        self.assertIsNone(self.memory.claim(self.agent, RECIPIENT))
        with self.store.transaction() as db:
            self.store._put(db, "wb_meeting", live["id"], {**live, "state": "ended"})
        resumed = self.memory.claim(self.agent, RECIPIENT)
        self.assertNotEqual(work["lease"], resumed["lease"])
        self.memory.check_work(self.agent, resumed, RECIPIENT, dispatch=True)
        with self.store.transaction() as db:
            self.memory.recover(db)
        self.assertIsNone(self.memory.claim(self.agent, RECIPIENT))
        self.assertFalse(self.memory.finish(self.agent, resumed, RECIPIENT, entries=[self.entry()]))
        self.assertEqual(self.entries(), [])
        jobs = self.memory.settings(self.owner, RECIPIENT)["sources"]
        self.assertEqual(next(job for job in jobs if job["meeting_id"] == "source")["error"], "interrupted")

    def test_turning_memory_off_drops_returned_content_and_does_not_opt_in_history(self):
        self.meeting("source", "2026-08-01", OLD_RULE)
        self.memory.backfill(self.owner, RECIPIENT, ["source"])
        work = self.memory.claim(self.agent, RECIPIENT)
        self.memory.check_work(self.agent, work, RECIPIENT, dispatch=True)
        self.memory.configure(self.owner, RECIPIENT, False)
        self.assertFalse(self.memory.finish(self.agent, work, RECIPIENT, entries=[self.entry()]))
        self.assertEqual(self.entries(), [])
        self.memory.configure(self.owner, RECIPIENT, True, realtime=True, history=False)
        self.assertIsNone(self.memory.claim(self.agent, RECIPIENT))
        manual = self.manual()
        live = self.meeting("live", "2026-09-04", state="active")
        selection = self.matches(live)
        self.assertEqual(selection["entries"][0]["id"], manual["id"])
        self.assertEqual(selection["history_references"], [])
        with self.assertRaises(LiveError):
            self.memory.settings(self.member, RECIPIENT)

    def test_forgetting_removes_prose_and_suppresses_rephrasing_but_allows_changed_scope(self):
        self.meeting("initial", "2026-08-01", OLD_RULE)
        self.learn("initial", self.entry())
        entry, = self.entries()
        self.memory.action(self.owner, entry["id"], "forget")
        with self.store.transaction() as db:
            raw = " ".join(row[0] for row in db.execute(
                "SELECT data FROM records WHERE kind LIKE 'wb_business_memory_%'"))
            self.assertNotIn(OLD_RULE, raw)
            self.assertEqual(db.execute("SELECT count(*) FROM wb_business_memory_terms").fetchone()[0], 0)
        same = "北区项目进行验收时以有效的样本数量计算"
        self.meeting("second", "2026-08-05", same)
        self.learn("second", self.entry(same))
        self.assertEqual([row["status"] for row in self.entries()], ["forgotten"])
        different = "北区项目第三批试点验收改为总样本数"
        self.meeting("third", "2026-08-06", different)
        self.learn("third", self.entry(different, scope="第三批试点", change="replace"))
        live = self.meeting("live", "2026-09-04", state="active")
        self.assertEqual(self.matches(live), {})
        self.assertEqual(self.matches(live, "北区项目第三批试点的验收")["entries"][0]["text"], different)

    def test_meeting_only_and_later_conflict_invalidate_captured_use(self):
        rule = self.manual()
        selected = self.meeting("selected", "2026-09-04")
        other = self.meeting("other", "2026-09-05", state="active")
        captured = self.matches(other)
        self.memory.action(self.owner, rule["id"], "only_meeting", "selected")
        with self.assertRaises(LiveError):
            self.recheck(other, captured)
        self.assertEqual(self.matches(other), {})
        self.assertEqual(self.matches(selected)["entries"][0]["id"], rule["id"])
        self.manual(text="北区项目验收看看本批数量")
        allowed = self.matches(other)
        self.manual(text="北区项目验收先查本批质量报告")
        with self.assertRaises(LiveError):
            self.recheck(other, allowed)

    def test_forgetting_also_suppresses_preexisting_paraphrase_on_read(self):
        self.meeting("source", "2026-08-01", OLD_RULE)
        self.learn("source", self.entry())
        original = self.entries()[0]
        rephrased = "北区项目验收以有效样本的数量为准"
        self.meeting("another", "2026-08-02", rephrased)
        self.learn("another", self.entry(rephrased))
        live = self.meeting("live", "2026-09-04", state="active")
        self.assertEqual(len(self.matches(live)["conflicts"]), 2)
        self.memory.action(self.owner, original["id"], "forget")
        self.assertEqual(self.matches(live), {})
        correction = self.manual(text=rephrased)
        self.assertEqual(self.matches(live)["entries"][0]["id"], correction["id"])

    def test_archived_auto_learning_requires_new_end_date_and_prior_model_permission(self):
        now = time.time()
        allowed = self.meeting("allowed", "2026-08-01", OLD_RULE)
        revoked = self.meeting("revoked", "2026-08-02", OLD_RULE, allowed=False)
        old = self.meeting("old", "2026-08-03", OLD_RULE)
        with self.store.transaction() as db:
            for meeting in (allowed, revoked):
                meeting["ended_at"] = now + 1
                self.store._put(db, "wb_meeting", meeting["id"], meeting)
            for meeting in (allowed, revoked, old):
                self.memory.schedule(db, meeting)
            jobs = [json.loads(row[0]) for row in db.execute(
                "SELECT data FROM records WHERE kind='wb_business_memory_job'")]
        self.assertEqual([job["meeting_id"] for job in jobs], ["allowed"])

    def test_gentle_pause_and_immediate_stop_control_learning_without_disabling_memory_use(self):
        self.manual()
        first = self.meeting("first", "2026-08-01", OLD_RULE)
        second = self.meeting("second", "2026-08-02", NEW_RULE)
        self.memory.backfill(self.owner, RECIPIENT, [first["id"], second["id"]])
        work = self.memory.claim(self.agent, RECIPIENT)
        self.memory.check_work(self.agent, work, RECIPIENT, dispatch=True)

        # Gentle pause: second queued job moves to paused; first dispatched job still finishes;
        # existing memories stay usable during live meetings.
        paused_view = self.memory.control_learning(self.owner, RECIPIENT, "pause")
        self.assertTrue(paused_view["learning_paused"])
        by_id = {row["meeting_id"]: row for row in paused_view["sources"]}
        self.assertEqual(by_id["first"]["status"], "running")
        self.assertEqual(by_id["second"]["status"], "paused")
        self.assertTrue(by_id["second"]["paused_by_user"])
        live = self.meeting("live", "2026-09-04", state="active")
        self.assertTrue(self.matches(live)["entries"])
        with self.store.transaction() as db:
            self.store._put(db, "wb_meeting", live["id"], {**live, "state": "ended"})
        self.assertTrue(self.memory.finish(self.agent, work, RECIPIENT, entries=[self.entry()]))
        self.assertIsNone(self.memory.claim(self.agent, RECIPIENT))

        # Resume queues the paused meeting; immediate stop marks a dispatched running job stopped.
        resumed = self.memory.control_learning(self.owner, RECIPIENT, "resume")
        self.assertFalse(resumed["learning_paused"])
        work2 = self.memory.claim(self.agent, RECIPIENT)
        self.assertEqual(work2["meeting_id"], "second")
        self.memory.check_work(self.agent, work2, RECIPIENT, dispatch=True)
        stopped = self.memory.control_learning(self.owner, RECIPIENT, "stop")
        self.assertTrue(stopped["learning_paused"])
        second_row = next(row for row in stopped["sources"] if row["meeting_id"] == "second")
        self.assertEqual(second_row["status"], "failed")
        self.assertEqual(second_row["error"], "stopped")
        self.assertFalse(self.memory.finish(self.agent, work2, RECIPIENT, entries=[self.entry(NEW_RULE)]))
        self.assertIsNone(self.memory.claim(self.agent, RECIPIENT))

        # Resuming a queue cannot silently authorize the stopped dispatch again.
        after_resume = self.memory.control_learning(self.owner, RECIPIENT, "resume")
        self.assertFalse(after_resume["learning_paused"])
        self.assertIsNone(self.memory.claim(self.agent, RECIPIENT))
        self.assertEqual(next(r["status"] for r in after_resume["sources"] if r["meeting_id"] == "second"), "failed")

    def test_resume_does_not_wake_auto_paused_jobs_and_same_period_configure_keeps_pause(self):
        auto_meeting = self.meeting("auto", "2026-08-01", OLD_RULE)
        manual_meeting = self.meeting("manual", "2026-08-02", NEW_RULE)
        self.memory.backfill(self.owner, RECIPIENT, [auto_meeting["id"]])
        with self.store.transaction() as db:
            key = f"{self.owner['project_id']}:{auto_meeting['id']}"
            src = self.memory._read(db, "wb_business_memory_source", key)
            src["automatic"] = True
            self.store._put(db, "wb_business_memory_source", key, src)

        # Opting out of automatic learning pauses automatic jobs without paused_by_user.
        opted_out = self.memory.configure(self.owner, RECIPIENT, True, learn_completed=False, learn_future=False)
        auto_row = next(r for r in opted_out["sources"] if r["meeting_id"] == "auto")
        self.assertEqual(auto_row["status"], "paused")
        self.assertFalse(auto_row["paused_by_user"])

        # Explicit backfill runs manual_meeting; pausing and calling resume must NOT wake auto_meeting.
        self.memory.backfill(self.owner, RECIPIENT, [manual_meeting["id"]])
        self.memory.control_learning(self.owner, RECIPIENT, "pause")
        # Updating learn_future/same-recipient config during same_active_period preserves learning_paused.
        same_period = self.memory.configure(self.owner, RECIPIENT, True, learn_completed=False, learn_future=False)
        self.assertTrue(same_period["learning_paused"])
        self.assertIsNone(self.memory.claim(self.agent, RECIPIENT))

        resumed = self.memory.control_learning(self.owner, RECIPIENT, "resume")
        by_id = {row["meeting_id"]: row for row in resumed["sources"]}
        self.assertEqual(by_id["manual"]["status"], "queued")
        self.assertEqual(by_id["auto"]["status"], "paused")
        claimed = self.memory.claim(self.agent, RECIPIENT)
        self.assertEqual(claimed["meeting_id"], "manual")


if __name__ == "__main__":
    unittest.main()
