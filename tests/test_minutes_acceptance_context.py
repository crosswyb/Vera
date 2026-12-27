"""A confirmed speaker is not proof of an unconditional first-person commitment."""

from copy import deepcopy
import json
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import patch

from live.minutes_pipeline import Quote, bind, catalog
from live.minutes_service import apply_events
from live.workbench_contracts import NewMeeting, Utterance
from tests.workbench_search_fixture import create_app


SHORT = "我来提交样片"
ORIGINAL = "我来提交样片。如果客户签字，我来提交样片。我来提交样片，这项承诺撤回。"


class MinutesAcceptanceContextTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        app = create_app(root / "state.sqlite3", {
            "TESTING": True,
            "WORKBENCH_ROOT": root / "meetings",
            "WORKBENCH_CAPABILITIES": {"model_enabled": True, "minutes_v2": True},
        })
        self.client = app.test_client()
        self.headers = {"Authorization": "Bearer fixture-owner-0"}
        wb = self.wb = app.extensions["workbench"]
        self.addCleanup(wb.store.close)
        owner, _, _, agent = [wb.store.authenticate(m["token"]) for m in wb.store.seed(fixture=True)["members"]]
        self.viewer = owner["id"]
        mid = wb.create(owner, NewMeeting(title="合成安排", data_scope="synthetic"))["id"]
        self.base = f"/live/v2/meetings/{mid}/minutes"
        wb.utterance(owner, mid, Utterance(text=ORIGINAL, segment_id="speech"))
        wb.control(owner, mid, "end")
        work = wb.summary_work(agent)
        self.meeting = work["meeting"]
        source = catalog(work["segments"])
        self.facts = []
        for index in (1, 2, 3):
            ref = bind(Quote(span=1, quote=SHORT, occurrence=index), source, {1})
            self.facts.append({
                "id": f"f-{index}", "kind": "action", "topic": "交付", "text": "提交样片",
                "status": "stated", "emphasized": False, "mentions": 1,
                "fields": {"deliverable": "提交样片"}, "roles": {}, "field_sources": {},
                "source_refs": [ref],
            })
        wb.finish_summary(agent, work, {
            "minutes_v2": True,
            "coverage": {"extract": 1, "review": 1, "expected": 1},
            "facts": self.facts,
        })

    def edit(self, key, **data):
        response = self.client.post(self.base + "/events", headers=self.headers, json={
            "key": key, "expected_revision": self.actions()["revision"], **data,
        })
        self.assertEqual(200, response.status_code, response.data)

    def actions(self):
        response = self.client.get(self.base + "?section=actions", headers=self.headers)
        self.assertEqual(200, response.status_code, response.data)
        return response.json

    def test_speaker_edit_uses_bound_occurrence_and_respects_manual_acceptance_and_undo(self):
        for fact in self.facts:
            self.edit(fact["id"], action="confirm", fact_id=fact["id"],
                      field="speaker", source_index=0, value="合成姓名")
        items = self.actions()["items"]
        self.assertEqual(["合成姓名"] * 3, [f["source_refs"][0]["confirmed_speaker"] for f in items])
        self.assertEqual(["合成姓名", None, None], [f["roles"].get("accepted") for f in items])
        self.assertNotIn("客户签字", json.dumps(items, ensure_ascii=False))
        self.edit("manual", action="confirm", fact_id="f-2", field="accepted", value="手动认领")
        self.assertEqual("手动认领", self.actions()["items"][1]["roles"]["accepted"])
        self.edit("undo-manual", action="undo", target_event="manual")
        self.assertNotIn("accepted", self.actions()["items"][1]["roles"])
        self.edit("undo-speaker", action="undo", target_event="f-1")
        self.assertNotIn("accepted", self.actions()["items"][0]["roles"])

    def test_confirmed_local_speaker_does_not_override_status_or_leak_into_shared_view(self):
        statuses = ("assigned", "conditional", "proposed", "cancelled", "superseded", "disputed")
        facts = [dict(deepcopy(self.facts[0]), id=status, status=status) for status in statuses]
        facts.append(dict(deepcopy(self.facts[0]), id="qualified", fields={"condition": "通过验收后"}))
        facts.extend(deepcopy(self.facts[1:]))
        ref = facts[0]["source_refs"][0]
        names = {(ref["segment_id"], ref["revision"]): "本机声纹姓名"}
        with patch("live.minutes_service._confirmed_segment_speakers", return_value=names):
            with self.wb.store.read_transaction(fenced=True) as db:
                local, shared = apply_events(db, self.meeting, "view", facts, self.viewer,
                                             wb=self.wb, _return_dual=True)
        self.assertEqual(["assigned"], [f["id"] for f in local if f["roles"].get("accepted")])
        self.assertNotIn("本机声纹姓名", json.dumps(shared, ensure_ascii=False))
        self.assertNotIn("客户签字", json.dumps(local, ensure_ascii=False))

    def test_unbound_stale_or_mismatched_short_quotes_cannot_imply_acceptance(self):
        facts = []
        for i, change in enumerate((
            {"start": 1, "end": len(SHORT) + 1},
            {"start": None, "end": None},
            {"revision": 2},
            {"segment_id": "missing"},
        )):
            fact = dict(deepcopy(self.facts[0]), id=f"invalid-{i}")
            fact["source_refs"][0].update(confirmed_speaker="合成姓名", **change)
            facts.append(fact)
        facts.append(dict(deepcopy(self.facts[0]), id="missing-id", source_refs=[
            {"quote": SHORT, "relation": "direct", "confirmed_speaker": "合成姓名"},
        ]))
        with self.wb.store.read_transaction(fenced=True) as db:
            result = apply_events(db, self.meeting, "view", facts, self.viewer,
                                  wb=self.wb, include_local_speakers=False)
        self.assertFalse(any("accepted" in f["roles"] for f in result))
