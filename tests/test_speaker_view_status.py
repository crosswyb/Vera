"""Opaque local visibility stamps, never an independent grant or model request."""
import unittest
from unittest.mock import patch

from tests import test_speaker_ask_guard as ask_fixture
from live.speaker_attribution import _get

ROUTE="/live/v2/speaker-privacy-status"


class ViewStatusTest(unittest.TestCase):
    def setUp(self):
        self.case=ask_fixture.SpeakerAskGuardTest("test_current_meeting_claim_uses_literal_local_quotes_and_never_calls_model_or_generic_search")
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.qa=self.case.qa

    def value(self):
        res=self.qa.client.get(ROUTE,headers=self.qa.owner)
        self.assertEqual(res.status_code,200,res.json)
        self.assertEqual(res.headers.get("Cache-Control"),"no-store")
        self.assertEqual(set(res.json),{"available","stamp"})
        self.assertRegex(res.json["stamp"],r"^[a-f0-9]{64}$")
        return res.json["stamp"]

    def test_neutral_stamp_fences_links_sources_and_revocation_not_general_chat_history(self):
        initial=self.value()
        person,ref=self.case.link(1)
        initial_link=self.value()
        self.assertNotEqual(initial,initial_link)
        res=self.case.ask_local("张总答应了什么？")
        self.assertTrue(res["private_speaker_read"]);self.assertEqual(res["speaker_view_stamp"],initial_link)
        self.assertIn("12 万元",res["answer"]);self.assertEqual(initial_link,self.value())
        self.assertEqual(self.case.provider.calls,[])
        key=self.qa.mid+":"+ref["segment_id"]
        with self.qa.wb.store.transaction() as db:
            segment=_get(db,"wb_segment",key)
            segment["text"]="经人工更正的合成文本"
            self.qa.wb.store._put(db,"wb_segment",key,segment)
        self.assertNotEqual(initial_link,self.value())
        before_disable=self.value()
        self.qa.enable(1,False)
        self.assertNotEqual(before_disable,self.value())

    def test_expiry_invalidates_without_any_write_and_other_project_never_perturbs_stamp(self):
        person,ref=self.case.link(1);now=2000000000
        ctl=self.qa.wb.speaker_view_status
        pid=person["person_id"]
        with patch.object(self.qa.wb.speaker_confirmed_evidence,"now",return_value=now),patch.object(ctl,"now",return_value=now):
            self.qa.call(self.case.evidence+"history-permission",{"person_id":pid,"expected_version":0,"confirmed":True,"enabled":True,
                       "expires_at":now+3,"refs":[ref]})
            before=self.value()
        with patch.object(ctl,"now",return_value=now+4):
            self.assertNotEqual(before,self.value())
            base=self.value()
            self.qa.wb.store.seed(synthetic=True)
            self.assertEqual(base,self.value())

    def test_audit_only_fences_owner_after_a_real_binding_exists(self):
        self.case.link(1)
        wb=self.qa.wb;mid=self.qa.mid
        base=self.value()
        with wb.store.transaction() as db:
            wb.store._put(db,"wb_claim_audit",mid,{"generation":1})
        self.assertEqual(base,self.value())
        with wb.store.transaction() as db:
            wb.store._put(db,"wb_speaker_audit_binding",mid+":qa-item",{"meeting_id":mid,"binding_version":1})
        bound=self.value();self.assertNotEqual(base,bound)
        with wb.store.transaction() as db:
            wb.store._put(db,"wb_claim_audit",mid,{"generation":2})
        regenerated=self.value();self.assertNotEqual(bound,regenerated)
        with wb.store.transaction() as db:
            db.execute("DELETE FROM records WHERE kind='wb_speaker_audit_binding' AND id=?",(mid+":qa-item",))
        self.assertNotEqual(regenerated,self.value())

    def test_unavailable_for_other_role_nonloopback_and_production_no_listing(self):
        self.assertEqual(self.qa.client.get(ROUTE,headers=self.qa.member).status_code,404)
        self.assertEqual(self.qa.client.get(ROUTE,headers=self.qa.owner,environ_overrides={"REMOTE_ADDR":"192.0.2.1"}).status_code,404)


    def test_long_owned_meeting_does_not_require_transcript_or_scan_window_data_to_refresh(self):
        self.case.link(1)
        wb=self.qa.wb;mid=self.qa.mid
        with wb.store.transaction() as db:
            grant=_get(db,"wb_speaker_local_grant",mid)
            # Windows strictly after this confirmed range: realistic histories exceed 2048.
            for offset in range(2200):
                wb.store._put(db,"wb_speaker_stable_window",f"{mid}:later:{offset}",{"project_id":grant["project_id"],"capture_epoch":"qa-later",
                     "source":"microphone","start_ms":offset*1000+10000,"end_ms":offset*1000+11000})
        self.value()
        with wb.store.read_transaction() as db:
            principal=_get(db,"member",_get(db,"wb_speaker_local_grant",mid)["owner_id"])
            seen=[]
            db.set_trace_callback(seen.append)
            try:wb.speaker_view_status.stamp(db,principal)
            finally:db.set_trace_callback(None)
            self.assertFalse(any("wb_speaker_stable_window" in sql or "wb_segment" in sql for sql in seen))
