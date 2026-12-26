"""Ordinary Ask paths and local speaker isolation using only synthetic fixtures."""
import os
import threading
import time
import unittest
from tests.loopback_http import LoopbackThreadingHTTPServer
from unittest.mock import patch

from live.meeting_ask import AskTurn
from live.speaker_ask_guard import parse_person_ask
from live.workbench_runtime import WorkbenchRuntime
from live_api import create_app
from tests import test_speaker_attribution as harness
from tests import test_workbench_ask_session as ask_harness


class SpeakerAskGuardTest(unittest.TestCase):
    def setUp(self):
        self.provider = LoopbackThreadingHTTPServer(("127.0.0.1",0),ask_harness.CaptureModel)
        self.provider.calls,self.provider.on_call=[],None
        thread=threading.Thread(target=self.provider.serve_forever,kwargs={"poll_interval":0.01},daemon=True)
        thread.start()
        self.addCleanup(self.provider.server_close)
        self.addCleanup(self.provider.shutdown)
        fake=patch.dict(os.environ,{"ZSJH_LIVE_MODEL_ENDPOINT":f"http://127.0.0.1:{self.provider.server_port}",
                    "ZSJH_LIVE_MODEL_PROVIDER":"openai_compatible","ZSJH_LIVE_MODEL_NAME":"speaker-synthetic-ask-spy",
                    "ZSJH_LIVE_MODEL_API_KEY":"","ZSJH_WB_MODEL_APPROVED":"true",
                    "ZSJH_WB_SEARCH_APPROVED":"false","ZSJH_WB_MODEL_REQUEST_LIMIT":"unlimited"})
        fake.start()
        self.addCleanup(fake.stop)
        self.qa=harness.AttributionTest("test_named_reading_opt_in_is_independent_and_respects_confirmed_boundaries")
        self.qa.setUp()
        self.addCleanup(self.qa.doCleanups)
        self.wb=self.qa.wb
        self.runtime=WorkbenchRuntime.configured(self.wb)
        self.addCleanup(self.runtime.close)
        self.refs,_,_=self.qa._archived_named_fixture()
        self.evidence=self.qa.base+"/speaker-evidence/"
        self.ask=self.qa.app.extensions["meeting_ask"]

    def link(self,index,classification="first_person_commitment",label="张总"):
        ref=self.refs[index]
        self.qa.apply(self.qa.preview([ref],label=label),"label-speaker-ask-"+str(index)+"000")
        version=self.qa.view(ref)["items"][0]["attribution_version"]
        linked=self.qa.call(self.evidence+"link",{"reference":ref,"expected_attribution_version":version,
            "expected_authorization_version":1,"create_person":True,"confirmed":True,"classification":classification})
        return linked,{"expected_link_version":linked["link_version"],"expected_authorization_version":1,
                       "expected_attribution_version":version,**ref}

    def start(self,*,global_scope=False):
        if global_scope:
            return self.qa.call("/live/v2/ask/session",{},status=201)["session_id"]
        return self.qa.call(self.qa.base+"/ask/session",{},status=201)["session_id"]

    def ask_local(self,question,*,global_scope=False,sid=None,**more):
        sid=sid or self.start(global_scope=global_scope)
        path="/live/v2/ask" if global_scope else self.qa.base+"/ask"
        return self.qa.call(path,{"session_id":sid,"question":question,**more})

    def allow_standard_model(self):
        recipient=self.qa.call("/live/v2/settings/memory/history")["recipient"]
        response=self.qa.client.put("/live/v2/settings/memory/history/"+self.qa.mid,
            json={"allowed":True,"recipient_id":recipient["recipient_id"]},headers=self.qa.owner)
        self.assertEqual(response.status_code,200,response.json)

    def test_current_meeting_claim_uses_literal_local_quotes_and_never_calls_model_or_generic_search(self):
        self.link(1)
        self.allow_standard_model()
        with patch.object(self.ask.evidence,"history_requested",side_effect=AssertionError("generic retrieval not permitted")):
            response=self.ask_local("张总答应了什么？")
        self.assertEqual(response["status"],"local")
        self.assertIn("原话不是 120 万元，是 12 万元。",response["answer"])
        left,right=response["answer_literals"][0]
        self.assertEqual(response["answer"][left:right],"张总： 原话不是 120 万元，是 12 万元。")
        self.assertEqual(self.provider.calls,[])

    def test_ordinary_model_path_remains_when_person_evidence_is_not_enabled(self):
        self.link(1)
        self.allow_standard_model()
        app=create_app(self.wb.store.path,{"TESTING":True,"WORKBENCH_ROOT":self.wb.store.path.parent/"meetings",
                      "WORKBENCH_SETTINGS_PATH":self.wb.store.path.parent/"providers.json"})
        normal=app.extensions["workbench"]
        self.addCleanup(normal.store.close)
        runtime=WorkbenchRuntime.configured(normal)
        self.addCleanup(runtime.close)
        client=app.test_client()
        headers=self.qa.owner
        recipient=client.get("/live/v2/settings/memory/history",headers=headers).json["recipient"]
        granted=client.put("/live/v2/settings/memory/history/"+self.qa.mid,
            json={"recipient_id":recipient["recipient_id"],"allowed":True},headers=headers)
        self.assertEqual(granted.status_code,200,granted.json)
        sid=client.post("/live/v2/ask/session",json={},headers=headers).json["session_id"]
        reply=client.post("/live/v2/ask",json={"scope_meeting_id":self.qa.mid,"session_id":sid,
            "question":"本场关于12万元的记录是什么？"},headers=headers)
        self.assertEqual(reply.status_code,200,reply.json)
        self.assertEqual(reply.json["status"],"answered")
        self.assertEqual(len(self.provider.calls),1)

    def test_known_names_nonstandard_syntax_and_unknown_mixed_text_do_not_leave_the_enabled_workspace(self):
        self.link(1)
        self.allow_standard_model()
        examples=("关于张总的供应合同怎么写？","张总提过的模型参数是什么？",
                  "请整理一下上周周顾问介绍的方案并写成采购摘要。",
                  "本场关于12万元的记录是什么？")
        results=[self.ask_local(q) for q in examples]
        self.assertTrue(all(result["status"]=="local" for result in results))
        self.assertEqual(len({result["answer"] for result in results}),1)
        self.assertIn("自由输入不会自动交给文字模型",results[0]["answer"])
        self.assertEqual(self.provider.calls,[])

    def test_same_name_does_not_collapse_after_filtering_to_first_person_promises(self):
        self.link(0,classification="reported_speech")
        self.link(2)
        response=self.ask_local("张总答应了什么")
        self.assertEqual(response["status"],"local")
        self.assertIn("相同称呼",response["answer"])
        self.assertNotIn("我来交",response["answer"])
        self.assertNotIn("原话不是",response["answer"])
        self.assertEqual(self.provider.calls,[])

    def test_previous_week_requires_separate_visible_history_selection_and_revoke_stops_it(self):
        link,selected=self.link(1)
        with self.wb.store.transaction() as db:
            meeting=self.wb.store._get(db,"wb_meeting",self.qa.mid)
            meeting["created_at"]=time.time()-7*86400
            self.wb._save(db,meeting)
        self.allow_standard_model()
        sid=self.start(global_scope=True)
        question="张总上周答应了什么"
        denied=self.ask_local(question,sid=sid,global_scope=True)
        self.assertNotIn("120 万元",denied["answer"])
        state_url=self.evidence+"history-permission?person_id="+link["person_id"]
        self.assertEqual(self.qa.call(state_url)["scope"],"off")
        approval={"person_id":link["person_id"],"expected_version":0,"enabled":True,
                  "expires_at":int(time.time())+3600,"refs":[selected],"confirmed":True}
        self.qa.call(self.evidence+"history-permission",approval)
        status=self.qa.call(state_url)
        self.assertEqual(status["scope"],"allowed")
        self.assertNotIn("meeting_id",status)
        self.assertNotIn("quote",status)
        ready=self.ask_local(question,sid=sid,global_scope=True)
        self.assertIn("120 万元",ready["answer"])
        self.assertEqual(ready["status"],"local")
        self.qa.call(self.evidence+"history-permission",{**approval,"expected_version":1,"enabled":False,
                                                        "expires_at":0,"refs":[]})
        lost=self.ask_local(question,sid=sid,global_scope=True)
        self.assertEqual(lost["answer"],denied["answer"])
        self.assertEqual(self.qa.call(state_url)["scope"],"off")
        self.assertEqual(self.provider.calls,[])

    def test_retained_generic_chat_has_no_private_text_and_elliptical_followup_stays_local(self):
        self.link(1)
        self.allow_standard_model()
        sid=self.start(global_scope=True)
        shown=self.ask_local("张总答应了什么",sid=sid,global_scope=True,scope_meeting_id=self.qa.mid)
        self.assertIn("张总",shown["answer"])
        saved=self.qa.call("/live/v2/ask/session/"+sid)
        self.assertNotIn("张总",str(saved))
        self.assertNotIn("120 万元",str(saved))
        self.ask.sessions.pop(sid)
        followup=self.ask_local("还有吗？",sid=sid,global_scope=True)
        self.assertEqual(followup["status"],"local")
        self.assertIn("单独写明",followup["answer"])
        self.assertEqual(self.provider.calls,[])

    def test_remote_or_member_cannot_read_approved_names_or_trigger_model(self):
        self.link(1)
        sid=self.start(global_scope=True)
        request={"session_id":sid,"question":"张总答应了什么","scope_meeting_id":self.qa.mid}
        remote=self.qa.client.post("/live/v2/ask",headers=self.qa.owner,json=request,
                                  environ_overrides={"REMOTE_ADDR":"192.0.2.38"})
        self.assertEqual(remote.status_code,200,remote.json)
        self.assertNotIn("张总",str(remote.json))
        self.assertIn("没有可用",remote.json["answer"])
        self.qa.call("/live/v2/ask",request,headers=self.qa.member,status=403)
        self.assertEqual(self.provider.calls,[])

    def test_legacy_pending_provider_approval_resumes_on_local_guard_not_model(self):
        self.link(1)
        self.allow_standard_model()
        sid=self.start()
        pending=AskTurn("张总答应了什么",state="approve",approval_id="3"*32,
                        expires=time.monotonic()+60,scope=self.qa.mid)
        self.ask.sessions[sid].turns[pending.id]=pending
        reply=self.qa.call(self.qa.base+"/ask",{"session_id":sid,"turn_id":pending.id,"approval_id":pending.approval_id})
        self.assertEqual(reply["status"],"local")
        self.assertIn("120 万元",reply["answer"])
        old=AskTurn("关于张总的供应合同怎么写？",state="approve",approval_id="4"*32,
                    expires=time.monotonic()+60,scope=self.qa.mid)
        self.ask.sessions[sid].turns[old.id]=old
        paused=self.qa.call(self.qa.base+"/ask",{"session_id":sid,"turn_id":old.id,"approval_id":old.approval_id})
        self.assertEqual(paused["status"],"local")
        self.assertNotIn("张总",paused["answer"])
        self.assertEqual(self.provider.calls,[])

    def test_recognizes_only_documented_shapes_and_never_guesses_by_name_substring(self):
        self.assertTrue(parse_person_ask("张总上周答应了什么").commitments_only)
        self.assertEqual(parse_person_ask("上周张总说过什么").when,"上周")
        self.assertTrue(parse_person_ask("张总说过什么？以及发我成本报告。").needs_selector)
        self.assertTrue(parse_person_ask("她刚才答应了哪些事？",previous_private=True).needs_selector)
        self.assertTrue(parse_person_ask("仅本机人物查询：不规则问句").needs_selector)
        for ordinary in ("模型刚才说了什么？","关于张总的供应合同怎么写？","张总提过的模型参数是什么？",
                         "讨论记录中有哪些尚未解决的问题？","梧桐项目能不能推进"):
            self.assertIsNone(parse_person_ask(ordinary),ordinary)
