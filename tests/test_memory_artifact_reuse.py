"""Owner confirmation, finished artifacts and raw source rights are separate planes."""
import json
from datetime import date
import unittest
from threading import Thread
from unittest.mock import patch

from tests import test_memory_learning_quality_runtime as quality
from tests.loopback_http import LoopbackThreadingHTTPServer
from tests import test_workbench_ask_session as ask
from tests import test_business_memory_lifecycle as legacy
from live.business_memory import BusinessMemory
from live.workbench_contracts import MeetingPermissions
from live.provider_settings import SearchService

RULE = "青杉样机验收须附复核单。"
QUESTION = "青杉样机验收需要附什么？"
RAW = "原始记录旁注：合成红鸟印章。"
UNRELATED = "灯塔用餐验收须由厨房填餐单。"


class ArtifactJourney(unittest.TestCase):
    setUp = quality.MemoryQualityRuntimeTest.setUp
    fixture_reply = quality.MemoryQualityRuntimeTest.fixture_reply
    default_reply = staticmethod(quality.MemoryQualityRuntimeTest.default_reply)
    meeting = quality.MemoryQualityRuntimeTest.meeting
    drain = quality.MemoryQualityRuntimeTest.drain
    tick = quality.MemoryQualityRuntimeTest.tick

    def api(self, method, path, data=None, status=200):
        result = self.app.test_client().open("/live/v2/"+path, method=method,
            headers={"Authorization": "Bearer fixture-owner-0"}, json=data)
        self.assertEqual(result.status_code, status, result.get_json())
        return result.get_json()

    def seed_a(self):
        def reply(prompt):
            for text, subject in ((RULE,"青杉样机"),(UNRELATED,"灯塔用餐")):
                if ref := quality.evidence_id(prompt, text):
                    return {"entries":[quality.draft(text, [ref], key="验收", subject=subject)]}
            return {"entries":[]}
        self.model_reply = reply
        mids = [self.meeting([RAW, RULE]), self.meeting([RULE]), self.meeting([UNRELATED])]
        self.drain()
        with self.store.read_transaction() as db:
            jobs = list(db.execute("SELECT id,data FROM records WHERE kind='wb_business_memory_job' ORDER BY id"))
        entries = self.memory.settings(self.owner,self.recipient)["entries"]
        rule = next(e for e in entries if e["text"] == RULE)
        self.assertEqual(rule["status"], "ready")
        self.assertEqual({s["meeting_id"] for s in rule["sources"]}, set(mids[:2]))
        return mids, rule["id"], jobs

    def switch(self):
        other = LoopbackThreadingHTTPServer(("127.0.0.1", 0), ask.CaptureModel)
        self.addCleanup(other.server_close)
        self.addCleanup(other.shutdown)
        other.calls, other.payloads = [], []
        other.on_call = lambda prompt: {"card_ids": [1]}
        Thread(target=other.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        settings = self.wb.provider_settings
        with settings.lock:
            candidate = settings.current.model_copy(update={"revision":settings.current.revision+1, "model":
                settings.current.model.model_copy(update={"name":"synthetic-receiver-b",
                                            "base_url":f"http://127.0.0.1:{other.server_port}"})})
            services = self.runtime.prepare_configuration(candidate)
            settings.commit(candidate)
            self.runtime.install_configuration(services,candidate.capabilities())
            self.wb.meeting_ask.sync_recipient()
        rid = self.wb.meeting_ask.current_recipient()["recipient_id"]
        self.assertNotEqual(rid,self.recipient)
        return other, rid

    def consent(self,rid):
        return self.api("PUT","settings/business-memory",{"recipient_id":rid,"enabled":True,"artifact_contract":1})

    def ask(self,sid,q=QUESTION,status=200):
        return self.api("POST","ask",{"session_id":sid,"question":q},status)

    def display(self,sid,reply,status=200):
        return self.api("POST","ask",{"session_id":sid,"turn_id":reply["turn_id"],"display":True},status)

    def test_normal_global_ask_switch_no_relearning_raw_or_provenance_attribution(self):
        mids, eid, jobs = self.seed_a()
        b,rid = self.switch()
        owner_view = self.api("GET","settings/business-memory")
        self.assertFalse(owner_view["artifact_authorized"])
        self.assertEqual(next(e["status"] for e in owner_view["entries"] if e["id"] == eid),"ready")
        # Legacy grant alone and merely visiting the settings do not open finished-card disclosure.
        self.api("PUT","settings/business-memory",{"recipient_id":rid,"enabled":True})
        with self.store.read_transaction() as db:
            self.assertIsNone(self.memory.artifact_selection(db,self.owner["project_id"],rid,QUESTION))
        self.assertFalse(b.calls)
        self.assertTrue(self.consent(rid)["artifact_authorized"])
        self.assertFalse(b.calls)
        sid = self.api("POST","ask/session",{},201)["session_id"]
        showing = self.display(sid,self.ask(sid))
        self.assertEqual(showing["status"],"answered")
        self.assertIn(RULE,showing["answer"])
        self.assertEqual(showing["citations"],[])
        self.assertEqual([c["id"] for c in showing["memory_basis"]],[eid])
        self.assertEqual(len(b.calls),1)
        prompt, = b.calls
        self.assertEqual(set(prompt),{"cards","question"})
        self.assertEqual([c["rule"] for c in prompt["cards"]],[RULE])
        self.assertEqual(set(prompt["cards"][0]),{"id","rule","scope","effective_on"})
        wire = json.dumps(b.payloads,ensure_ascii=False)
        for forbidden in [RAW,UNRELATED,eid,*mids,"utterances","previous_turns"]:
            self.assertNotIn(forbidden,wire)
        with self.store.read_transaction() as db:
            self.assertEqual(jobs,list(db.execute("SELECT id,data FROM records WHERE kind='wb_business_memory_job' ORDER BY id")))
            config = self.memory._config(db,self.owner["project_id"])
            self.assertFalse(config["learn_future"] or config["learn_completed"] or config["realtime"] or config["history"])
            record = next(db.execute("SELECT data FROM records WHERE kind='wb_ask_turn'"))[0]
            self.assertNotIn(RULE,record)
            self.assertNotIn(RAW,record)
        self.assertIn(RULE,self.api("GET","ask/session/"+sid)["turns"][0]["answer"])
        historical = self.ask(sid,"哪次会议谁说过青杉样机验收须附复核单？")
        self.assertNotEqual(historical["status"],"answered")
        self.assertEqual(len(b.calls),1)
        # Removing a single source does not orphan a complete independently reviewed duplicate.
        self.memory.exclude(self.owner,mids[0],True)
        self.display(sid,self.ask(sid))
        self.memory.exclude(self.owner,mids[1],True)
        self.assertNotIn(RULE,self.api("GET","ask/session/"+sid)["turns"][0]["answer"])
        self.assertEqual(len(b.calls),2)

    def test_search_only_change_retains_cards_and_raw_revocation_is_independent(self):
        mids, eid, _ = self.seed_a()
        self.consent(self.recipient)
        settings = self.wb.provider_settings
        search = SearchService(provider="tavily", base_url="http://127.0.0.1:1/fixture",
                               enabled=True, use_model_key=False, api_key="fixture-only")
        settings.current = settings.current.model_copy(update={"search": search})
        self.wb.meeting_ask.sync_recipient()
        self.wb.capabilities["search_enabled"] = True
        mid = mids[0]
        with self.store.read_transaction() as db:
            before = self.store._get(db,"wb_meeting",mid)["permissions"]
        self.assertTrue(before["model"])
        self.wb.permissions(self.owner,mid,MeetingPermissions(model=True,search=not before.get("search")))
        with self.store.read_transaction() as db:
            after = self.store._get(db,"wb_meeting",mid)["permissions"]
            self.assertEqual(self.memory._permission({"permissions":after}),self.memory._permission({"permissions":before}))
            self.assertTrue(self.memory.artifact_selection(db,self.owner["project_id"],self.recipient,QUESTION))
            self.assertEqual(len(self.memory._view(db,self.owner["project_id"],self.recipient)["entries"]),2)
        # Ask history permission can be withdrawn without revoking distinct learning-source provenance.
        self.api("PUT","settings/memory/history/"+mid,{"recipient_id":self.recipient,"allowed":False})
        with self.store.read_transaction() as db:
            self.assertTrue(self.memory.artifact_selection(db,self.owner["project_id"],self.recipient,QUESTION))

    def test_untouched_existing_permissions_rollback_and_explicit_disable(self):
        self.seed_a()
        b,rid = self.switch()
        self.api("PUT","settings/business-memory",{"recipient_id":rid,"enabled":True,
                 "learn_future":True,"allow_history_questions":True,"realtime":True,"history":True})
        self.consent(rid)
        self.assertTrue(self.api("GET","settings/memory/history")["default_allowed"])
        with self.store.read_transaction() as db:
            cfg=self.memory._config(db,self.owner["project_id"])
            self.assertTrue(all(cfg[k] for k in ("learn_future","realtime","history")))
        sid=self.api("POST","ask/session",{},201)["session_id"]
        finished=self.ask(sid)
        with patch.dict("os.environ",{"VERA_DISABLE_FINISHED_MEMORY_ASK":"1"}):
            self.display(sid,finished,status=409)
            with self.store.read_transaction() as db:
                self.assertIsNone(self.memory.artifact_selection(db,self.owner["project_id"],rid,QUESTION))
                self.assertTrue(self.memory._config(db,self.owner["project_id"])["learn_future"])
                self.assertGreater(len(self.memory._view(db,self.owner["project_id"],rid)["entries"]),0)
        self.api("PUT","settings/business-memory",{"recipient_id":rid,"enabled":True,
                 "learn_future":False,"allow_history_questions":False})
        self.assertFalse(self.api("GET","settings/memory/history")["default_allowed"])
        with self.store.read_transaction() as db:
            self.assertFalse(self.memory._config(db,self.owner["project_id"])["learn_future"])
        self.assertEqual(len(b.calls),1)

    def test_card_version_change_and_deletion_remove_old_answer(self):
        mids,eid,_=self.seed_a()
        b,rid=self.switch()
        self.consent(rid)
        sid=self.api("POST","ask/session",{},201)["session_id"]
        result=self.ask(sid)
        item=next(e for e in self.memory.settings(self.owner,rid)["entries"] if e["id"]==eid)
        edit={k:item[k] for k in ("kind","subject","key","scope","text","aliases","effective_on","pinned")}
        changed=self.memory.edit(self.owner,{**edit,"text":"青杉样机验收须附新版复核单。","expected_version":item["version"]},eid)
        self.assertEqual(changed["origin"],"corrected")
        self.display(sid,result,status=409)
        out=self.display(sid,self.ask(sid))
        self.assertIn("新版复核单",out["answer"])
        self.assertEqual(out["memory_basis"][0]["version"],changed["version"])
        with self.store.transaction() as db:
            self.memory.forget_meeting(db,mids[0],self.owner["project_id"])
            self.assertEqual(0,db.execute("SELECT count(*) FROM records WHERE kind LIKE 'wb_memory_artifact_%' AND id LIKE ?",
                                         ("%:"+mids[0]+":%",)).fetchone()[0])
        self.assertEqual(self.api("GET","ask/session/"+sid)["turns"][0]["status"],"forgotten")
        self.assertEqual(len(b.calls),2)

    def test_revocation_at_dispatch_and_after_response_fails_closed(self):
        self.seed_a()
        b,rid = self.switch()
        self.consent(rid)
        sid = self.api("POST","ask/session",{},201)["session_id"]
        actual = self.runtime.model.ask_from_artifacts
        def fail_before_wire(content, **hooks):
            self.memory.configure(self.owner,rid,False)
            return actual(content,**hooks)
        with patch.object(self.runtime.model,"ask_from_artifacts",side_effect=fail_before_wire):
            self.ask(sid,status=409)
        self.assertEqual(len(b.calls),0)
        self.consent(rid)
        result=self.ask(sid)
        self.assertEqual(result["status"],"answered")
        self.memory.configure(self.owner,rid,False)
        self.display(sid,result,status=409)
        self.assertEqual(self.api("GET","ask/session/"+sid)["turns"],[])
        self.assertEqual(len(b.calls),1)
        self.consent(rid)
        def during(_):
            self.memory.configure(self.owner,rid,False)
            return {"card_ids":[1]}
        b.on_call=during
        self.ask(sid,status=409)
        self.assertEqual(len(b.calls),2)
        self.assertEqual(self.api("GET","ask/session/"+sid)["turns"],[])

    def test_unknown_or_ambiguous_model_reply_never_falls_back_to_raw(self):
        self.seed_a()
        b,rid = self.switch()
        self.consent(rid)
        sid=self.api("POST","ask/session",{},201)["session_id"]
        b.on_call=lambda _: {"card_ids":[3]}
        self.ask(sid,status=502)
        self.assertEqual(len(b.calls),1)
        self.assertEqual(set(b.calls[0]),{"cards","question"})

    def test_history_intent_never_substitutes_artifact_and_still_checks_permission(self):
        mids,_,_=self.seed_a()
        with self.store.transaction() as db:
            meeting=self.store._get(db,"wb_meeting",mids[0])
            meeting["title"]="青杉专题评审"
            self.wb._save(db,meeting)
        b,rid=self.switch()
        self.consent(rid)
        b.on_call=ask.CaptureModel.reply
        questions=[
            "回看青杉专题评审的样机验收需要附什么？",
            date.today().isoformat()+"青杉样机验收怎么定的？",
            "青杉样机验收最终签了字吗？",
            "青杉样机验收怎么定的，当时提到复核单了吗？",
            "青杉样机验收谁负责？",
        ]
        for q in questions:
            sid=self.api("POST","ask/session",{},201)["session_id"]
            result=self.ask(sid,q)
            self.assertIn(result["status"],{"choose","approve","local"},q)
            self.assertFalse(b.calls)
        grant={"allowed":True,"recipient_id":rid}
        self.api("PUT","settings/memory/history/"+mids[0],grant)
        sid=self.api("POST","ask/session",{},201)["session_id"]
        out=self.display(sid,self.ask(sid,questions[0]))
        self.assertEqual(out["source_meeting_id"],mids[0])
        self.assertTrue(out["citations"])
        self.assertNotIn("memory_basis",out)
        self.assertEqual(len(b.calls),1)
        self.assertIn("utterances",b.calls[0])
        self.assertNotIn("cards",b.calls[0])
        sid=self.api("POST","ask/session",{},201)["session_id"]
        b.on_call=lambda prompt: {"card_ids":[1]}
        self.assertIn(RULE,self.display(sid,self.ask(sid))["answer"])
        self.assertEqual(set(b.calls[-1]),{"cards","question"})

    def test_empty_cards_use_original_history_permission_or_single_approval(self):
        mids,_,_=self.seed_a()
        b,rid=self.switch()
        self.consent(rid)
        b.on_call=lambda prompt: {"card_ids":[]} if "cards" in prompt else ask.CaptureModel.reply(prompt)
        sid=self.api("POST","ask/session",{},201)["session_id"]
        result=self.ask(sid)
        if result["status"]=="choose":
            mid=next(m["meeting_id"] for m in result["candidates"] if m["meeting_id"] in mids[:2])
            result=self.api("POST","ask",{"session_id":sid,"turn_id":result["turn_id"],"meeting_id":mid})
        self.assertEqual(result["status"],"approve")
        self.assertEqual(len(b.calls),1)
        self.assertEqual(set(b.calls[0]),{"cards","question"})
        self.assertNotIn("utterances",b.calls[0])
        approved=self.api("POST","ask",{"session_id":sid,"turn_id":result["turn_id"],"approval_id":result["approval_id"]})
        out=self.display(sid,approved)
        self.assertTrue(out["citations"])
        self.assertNotIn("memory_basis",out)
        self.assertIn("utterances",b.calls[1])
        self.assertNotIn("cards",b.calls[1])
        for mid in mids[:2]:
            self.api("PUT","settings/memory/history/"+mid,{"allowed":True,"recipient_id":rid})
        sid=self.api("POST","ask/session",{},201)["session_id"]
        result=self.ask(sid)
        if result["status"]=="choose":
            mid=next(m["meeting_id"] for m in result["candidates"] if m["meeting_id"] in mids[:2])
            result=self.api("POST","ask",{"session_id":sid,"turn_id":result["turn_id"],"meeting_id":mid})
        self.assertTrue(self.display(sid,result)["citations"])
        self.assertEqual(len(b.calls),4)
        self.assertIn("cards",b.calls[2])
        self.assertIn("utterances",b.calls[3])


class ArtifactLineage(unittest.TestCase):
    setUp=legacy.BusinessMemoryTest.setUp
    meeting=legacy.BusinessMemoryTest.meeting
    learn=legacy.BusinessMemoryTest.learn
    entry=legacy.BusinessMemoryTest.entry
    def select(self,rid="receiver-b"):
        with self.store.read_transaction() as db:
            return self.memory.artifact_selection(db,self.project,rid,"北区项目验收怎么做？")
    def test_upgrade_missing_evidence_and_old_raw_grants_remain_denied(self):
        self.meeting("first","2026-08-01",legacy.OLD_RULE)
        self.learn("first",self.entry())
        with self.store.transaction() as db:
            db.execute("DELETE FROM records WHERE kind in ('wb_memory_artifact_source','wb_memory_artifact_revoked')")
            db.execute("DELETE FROM records WHERE kind='wb_schema' AND id='finished_memory_source_receipts_v1'")
        self.memory=BusinessMemory(self.memory.wb)
        self.assertIsNone(self.select(legacy.RECIPIENT))
        self.memory.configure(self.owner,"receiver-b",True,artifact_contract=1)
        self.assertEqual(self.select()["cards"][0]["text"],legacy.OLD_RULE)
        active=self.meeting("new","2026-09-01",state="active")
        self.assertFalse(self.memory.match(self.agent,active,[legacy.TEXT],"receiver-b"))
        # Issuing B its own separate source grant does not replace the existing derived artifact.
        self.memory.backfill(self.owner,"receiver-b",["first"])
        self.assertEqual(self.select()["cards"][0]["text"],legacy.OLD_RULE)
        self.memory.exclude(self.owner,"first",True)
        self.assertIsNone(self.select())
        self.memory.exclude(self.owner,"first",False)
        self.assertIsNone(self.select())
    def test_previous_model_after_roundtrip_needs_new_confirmation_and_forgotten_is_not_relearned(self):
        self.meeting("first","2026-08-01",legacy.OLD_RULE)
        self.learn("first",self.entry())
        self.memory.configure(self.owner,legacy.RECIPIENT,True,artifact_contract=1)
        initial=self.select(legacy.RECIPIENT)["cards"][0]
        self.memory.configure(self.owner,"receiver-b",True,artifact_contract=1)
        self.assertIsNone(self.select(legacy.RECIPIENT))
        self.assertEqual(self.select()["cards"][0],initial)
        self.memory.configure(self.owner,legacy.RECIPIENT,True)
        self.assertIsNone(self.select(legacy.RECIPIENT))
        self.memory.configure(self.owner,legacy.RECIPIENT,True,artifact_contract=1)
        self.assertEqual(self.select(legacy.RECIPIENT)["cards"][0],initial)
        self.memory.action(self.owner,initial["id"],"forget")
        self.memory.configure(self.owner,"receiver-b",True,artifact_contract=1)
        self.assertIsNone(self.select())
        self.assertIsNone(self.memory.claim(self.agent,"receiver-b"))
    def test_old_writer_deletion_and_disable_during_rollback_cannot_revive_a_card_grant(self):
        self.meeting("first","2026-08-01",legacy.OLD_RULE)
        self.learn("first",self.entry())
        self.memory.configure(self.owner,"receiver-b",True,artifact_contract=1)
        self.assertTrue(self.select())
        # Simulate the exact old writer: change old fields without removing new fields.
        with self.store.transaction() as db:
            cfg=self.memory._config(db,self.project)
            self.store._put(db,"wb_business_memory_settings",self.project,{**cfg,"enabled":False})
            cfg=self.memory._config(db,self.project)
            self.store._put(db,"wb_business_memory_settings",self.project,{**cfg,"enabled":True})
        self.assertIsNone(self.select())
        self.memory.configure(self.owner,"receiver-b",True,artifact_contract=1)
        self.assertTrue(self.select())
        with self.store.transaction() as db:
            db.execute("DELETE FROM records WHERE kind='wb_business_memory_source' AND id=?",(self.project+":first",))
            self.assertEqual(db.execute("SELECT count(*) FROM records WHERE kind IN ('wb_memory_artifact_source','wb_memory_artifact_revoked')").fetchone()[0],0)
        self.assertIsNone(self.select())
    def test_partial_support_freezes_view_artifacts_realtime_and_recall(self):
        full="北区项目验收只计有效样本数，夜班须附复核单"
        partial="北区项目验收只计有效样本数"
        self.meeting("complete","2026-08-01",full)
        self.meeting("partial","2026-08-02",partial)
        self.learn("complete",self.entry(text=full))
        self.learn("partial",self.entry(text=full,quote=partial))
        self.memory.configure(self.owner,legacy.RECIPIENT,True,artifact_contract=1,realtime=True)
        current=self.meeting("live","2026-09-01",state="active")
        old=self.memory.match(self.agent,current,legacy.TEXT,legacy.RECIPIENT)
        self.assertEqual(old["entries"][0]["text"],full)
        with self.store.read_transaction() as db:
            self.assertTrue(self.memory.ask_recall(db,self.project,legacy.RECIPIENT,None,lambda _:True,legacy.TEXT)["anchors"])
        self.memory.exclude(self.owner,"complete",True)
        self.assertFalse(self.memory.match(self.agent,current,legacy.TEXT,legacy.RECIPIENT))
        self.assertIsNone(self.select(legacy.RECIPIENT))
        remaining,=self.memory.settings(self.owner,legacy.RECIPIENT)["entries"]
        self.assertEqual(remaining["status"],"unavailable")
        self.assertEqual(remaining["text"],"")
        with self.store.read_transaction() as db:
            self.assertFalse(self.memory.ask_recall(db,self.project,legacy.RECIPIENT,None,lambda _:True,legacy.TEXT)["anchors"])
            self.assertEqual(self.memory.ask_meeting_overview_anchors(db,self.project,legacy.RECIPIENT,"partial",lambda _:True),[])
            with self.assertRaises(legacy.LiveError):
                self.memory.check_match(db,self.agent,current,old,legacy.RECIPIENT)

    def test_invalid_sibling_does_not_block_card_but_valid_sibling_still_can(self):
        self.meeting("stable","2026-08-01",legacy.OLD_RULE)
        self.learn("stable",self.entry())
        self.meeting("unready","2026-08-02",legacy.NEW_RULE)
        self.learn("unready",self.entry(text=legacy.NEW_RULE,confidence="inferred"))
        self.memory.configure(self.owner,"receiver-b",True,artifact_contract=1)
        self.assertEqual([c["text"] for c in self.select()["cards"]],[legacy.OLD_RULE])
        self.memory.configure(self.owner,legacy.RECIPIENT,True)
        self.meeting("credible","2026-08-03","接下来："+legacy.NEW_RULE)
        self.learn("credible",self.entry(text=legacy.NEW_RULE,quote="接下来："+legacy.NEW_RULE))
        self.memory.configure(self.owner,"receiver-b",True,artifact_contract=1)
        self.assertIsNone(self.select())
        self.memory.exclude(self.owner,"credible",True)
        self.assertEqual([c["text"] for c in self.select()["cards"]],[legacy.OLD_RULE])

    def test_remaining_unreviewed_fragment_does_not_prove_complete_rule(self):
        entry={"origin":"learned","artifact_reduced":True,"groups":[{},{}],"text":"样机必须附复核单","scope":"夜班"}
        group={"grounded":True}
        complete=lambda text: self.memory._whole_artifact_supported(entry,[(group,[{"quote":text}])])
        self.assertFalse(complete("复核单"))
        self.assertFalse(complete("夜班：并没有决定样机必须附复核单"))
        self.assertFalse(complete("夜班：样机必须附复核单，这是已经撤销的旧规则。"))
        self.assertTrue(complete("夜班：样机必须附复核单。"))
    def test_legacy_orphan_never_reconstructed_from_entry_or_jobs(self):
        self.meeting("first","2026-08-01",legacy.OLD_RULE)
        self.learn("first",self.entry())
        with self.store.transaction() as db:
            db.execute("DELETE FROM records WHERE kind IN ('wb_memory_artifact_source','wb_business_memory_source')")
            db.execute("DELETE FROM records WHERE kind='wb_schema' AND id='finished_memory_source_receipts_v1'")
        self.memory=BusinessMemory(self.memory.wb)
        self.memory.configure(self.owner,"receiver-b",True,artifact_contract=1)
        self.assertIsNone(self.select())
        entry,=self.memory.settings(self.owner,"receiver-b")["entries"]
        self.assertEqual(entry["status"],"unavailable")
        self.assertIn("待核对",entry["artifact_notice"])
