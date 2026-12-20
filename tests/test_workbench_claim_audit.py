"""Track 2 post-meeting claim audit (V7.1-FAST) guardrails, lifecycle, promote and security tests."""

from concurrent.futures import Future
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError

from live.business_memory import extract_percentage_tokens, extract_percentages
from live.claim_audit import (
    CLAIM_AUDIT_RECORD,
    STAGE3_MAX_CANDIDATES,
    AuditAdjudicateOutput,
    AuditDiscoveryOutput,
    AuditGroup,
    build_audit_windows,
    check_number_warnings,
    consolidate_candidates,
    enforce_output_caps,
    run_claim_audit_pipeline,
    split_overmerged_group,
    validate_stage3_coverage,
)
from live.failure_diagnostics import STAGES, describe_failure
from live.output_validation import OutputValidationError, issues_for
from live.provider_settings import ModelService
from live.reference_index_maintenance import _startup_scope_safe
from live.workbench_contracts import (
    ClaimAuditPromoteRequest,
    MeetingPermissions,
    NewMeeting,
    TranscriptCorrection,
    Utterance,
)
from live.workbench_runtime import TextModel, WorkbenchRuntime
from tests.workbench_search_fixture import create_app


class _FakeAuditModel:
    """Minimal TextModel-compatible stub driving deterministic V7.1-FAST pipeline tests."""

    def __init__(self, open_responses, gap_responses, stage3_responses):
        self.open_responses = list(open_responses)
        self.gap_responses = list(gap_responses)
        self.stage3_responses = list(stage3_responses)
        self.calls = []

    def _usage_scope(self, stage, *, correction=False):
        from contextlib import nullcontext
        return nullcontext()

    def _structured(self, system, content, contract, *, usage_stage=None, before_request=None,
                    before_dispatch=None, on_response=None, **kwargs):
        if before_request:
            before_request()
        if before_dispatch:
            before_dispatch()
        self.calls.append((usage_stage, content))
        if on_response:
            on_response()
        if usage_stage == "audit_open":
            raw = self.open_responses.pop(0)
        elif usage_stage == "audit_gap":
            raw = self.gap_responses.pop(0)
        else:
            raise AssertionError(f"unexpected stage {usage_stage}")
        return contract.model_validate(raw)

    def call(self, system, content, *, audit=False, before_request=None, before_dispatch=None,
             on_response=None, **kwargs):
        if before_request:
            before_request()
        if before_dispatch:
            before_dispatch()
        self.calls.append(("audit_adjudicate", content))
        if on_response:
            on_response()
        return self.stage3_responses.pop(0)


class ClaimAuditGuardrailTests(unittest.TestCase):
    def test_extract_percentages_fixes_greedy_bai_and_variants(self):
        cases = [
            ("覆盖率从百分之六十百分之八十跳变", {60.0, 80.0}),
            ("压测通过率达到百分之80，另标注百分之〇点五", {80.0, 0.5}),
            ("核心指标提升30.5%与全量100％", {30.5, 100.0}),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(extract_percentages(text), expected)
        tokens = extract_percentage_tokens("百分之六十百分之八十")
        self.assertEqual([val for _, val in tokens], [60.0, 80.0])

    def test_cross_epoch_timeline_and_guardrail2_splits(self):
        # Capture epoch reset: raw audio_start_ms resets to 1000ms in epoch-2,
        # monotonic timeline_ms must keep growing >180s apart.
        segs = [
            {"id": "seg-1", "revision": 1, "text": "星桥网关压测通过率百分之八十，覆盖三千接口。", "audio_start_ms": 1000, "capture_epoch": "ep-1", "source": "microphone", "event_seq": 1},
            {"id": "seg-2", "revision": 1, "text": "云海存储压缩率百分之八十，仅统计测试冷盘。", "audio_start_ms": 20000, "capture_epoch": "ep-1", "source": "microphone", "event_seq": 2},
            {"id": "seg-3", "revision": 1, "text": "后勤排班表暂定下周三统一更新。", "audio_start_ms": 260000, "capture_epoch": "ep-1", "source": "microphone", "event_seq": 3},
            {"id": "seg-4", "revision": 1, "text": "灯塔终端固件加密模块尚未完成渗透复测。", "audio_start_ms": 1000, "capture_epoch": "ep-2", "source": "microphone", "event_seq": 4},
        ]
        windows, s_to_seg, timeline, note = build_audit_windows(segs)
        self.assertEqual(len(windows), 1)
        self.assertIsNone(note)
        self.assertGreater(timeline["S4"]["timeline_ms"] - timeline["S1"]["timeline_ms"], 180_000)

        cand_map = {
            "C1": {"s": "S1", "related_s": [], "object": "星桥网关压测通过率80%", "segment_pcts": {80.0}},
            "C2": {"s": "S2", "related_s": [], "object": "云海存储压缩率80%", "segment_pcts": {80.0}},
            "C3": {"s": "S4", "related_s": [], "object": "灯塔终端固件加密模块", "segment_pcts": set()},
        }
        # C1 and C2 share 80% with disjoint denominators -> must split!
        # C3 is >180s away and unrelated -> must split!
        clusters, reasons = split_overmerged_group(["C1", "C2", "C3"], cand_map, timeline)
        self.assertEqual(len(clusters), 3)
        self.assertIn("distant_unrelated_clusters", reasons)
        self.assertIn("same_pct_distinct_denominator", reasons)

        # Transitive cross-link via related_s preserves true contradiction across >180s!
        cand_map_linked = {
            "C1": {"s": "S1", "related_s": ["S4"], "object": "星桥网关隔离边界", "segment_pcts": set()},
            "C3": {"s": "S4", "related_s": [], "object": "星桥网关外网接入", "segment_pcts": set()},
        }
        linked_clusters, _ = split_overmerged_group(["C1", "C3"], cand_map_linked, timeline)
        self.assertEqual(len(linked_clusters), 1)

    def test_enforce_output_caps_demotes_p0_over_5_and_prunes_over_22(self):
        items = []
        for idx in range(25):
            items.append({
                "tier": "P0" if idx < 7 else "P1",
                "title": f"合成核验条目 {idx}",
                "origins": ["open_claims", "adversarial_gaps"] if idx in {1, 2, 3, 4, 5} else ["open_claims"],
                "source_refs": [{"segment_id": f"seg-{idx}", "revision": 1}],
                "_has_high": idx < 10,
                "_member_count": 2 if idx < 15 else 1,
            })
        demoted, pruned = enforce_output_caps(items, max_p0=5, max_total=22)
        self.assertEqual(demoted, 2)
        self.assertEqual(pruned, 3)
        self.assertEqual(len(items), 22)
        self.assertEqual(sum(1 for it in items if it["tier"] == "P0"), 5)

    def test_stage3_tolerates_unknown_placeholder_and_falls_back_on_malformed_repair(self):
        parsed = AuditAdjudicateOutput.model_validate({
            "groups": [{
                "primary": "C1",
                "members": ["C1", "C9_NONE"],
                "tier": "P0",
                "title": "星桥网关核心配置未复测即承诺上线",
                "impact": "影响正式交付稳定性",
                "route": "internal",
                "needed_evidence": "压测报告",
            }],
            "dropped_ids": ["C2"],
        })
        # Harmless placeholder C9_NONE must NOT fail when all valid C1/C2 are covered.
        validate_stage3_coverage(parsed, {"C1", "C2"})

        # Malformed repair after missing C2 falls back gracefully to valid attempt-1 parse.
        segs = [
            {"id": "seg-1", "revision": 1, "text": "星桥网关声称并发提升百分之五十但未做压测。", "audio_start_ms": 1000, "source": "microphone", "event_seq": 1},
            {"id": "seg-2", "revision": 1, "text": "预算口径按单节点翻倍估算尚未核实。", "audio_start_ms": 5000, "source": "microphone", "event_seq": 2},
        ]
        model = _FakeAuditModel(
            open_responses=[{"items": [
                {"s": "S1", "related_s": [], "severity": "high", "object": "星桥网关并发", "title": "星桥网关声称并发提升50%缺少压测", "impact": "误判容量", "route": "internal", "needed_evidence": "压测日志"},
                {"s": "S2", "related_s": [], "severity": "medium", "object": "预算口径", "title": "预算按单节点翻倍估算未核实", "impact": "预算失真", "route": "clarify", "needed_evidence": "成本表"},
            ]}],
            gap_responses=[{"items": []}],
            stage3_responses=[
                # Attempt 1 misses C2 -> triggers 1-shot repair
                {"groups": [{
                    "primary": "C1", "members": ["C1"], "tier": "P0",
                    "title": "星桥网关宣称并发提升80%缺少同条件压测", "impact": "上线扩容失准",
                    "route": "internal", "needed_evidence": "压测日志", "live_research_worthy": False,
                }], "dropped_ids": []},
                # Attempt 2 returns malformed JSON string -> must gracefully fall back to Attempt 1!
                "not valid json at all",
            ],
        )
        res = run_claim_audit_pipeline(model, segs, meeting_id="m-synth-1")
        self.assertEqual(len(res["items"]), 1)
        self.assertEqual(res["items"][0]["tier"], "P0")
        # Guardrail 3 flags 80% unmatched in S1 (which says 百分之五十 = 50%)
        self.assertEqual(res["items"][0]["number_warnings"], [{"value": "80%", "reason": "unmatched_in_source_refs"}])

    def test_payload_audit_mode_and_output_validation_fields(self):
        deepseek = ModelService(provider="deepseek", base_url="https://api.deepseek.com", name="deepseek-chat",
                                api_key="k", thinking="enabled", max_tokens=32768)
        payload = deepseek.payload("sys", {"a": 1}, audit=True)
        self.assertEqual(payload["thinking"], {"type": "disabled"})
        self.assertEqual(payload["max_tokens"], 8192)

        reasoning = ModelService(provider="openai_compatible", base_url="https://api.openai.com/v1", name="gpt-5",
                                 api_key="k", reasoning_effort="high", max_tokens=16384)
        r_payload = reasoning.payload("sys", {"a": 1}, audit=True)
        self.assertEqual(r_payload["reasoning_effort"], "none")
        self.assertEqual(r_payload["max_completion_tokens"], 8192)

        with self.assertRaises(ValidationError) as ctx:
            AuditGroup.model_validate({"primary": "C1", "members": [], "title": "x", "impact": "y", "needed_evidence": "z"})
        found_fields = {issue["field"] for issue in issues_for(ctx.exception)}
        self.assertIn("members", found_fields)
        self.assertNotIn("unknown_field", found_fields)


class ClaimAuditWorkbenchLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.app = create_app(root / "state.sqlite3", {
            "TESTING": True,
            "WORKBENCH_ROOT": root / "meetings",
            "WORKBENCH_CAPABILITIES": {
                "model_enabled": True,
                "search_enabled": True,
                "claim_audit_enabled": True,
                "scene_gate_enabled": True,
            },
        })
        self.wb = self.app.extensions["workbench"]
        seed = self.wb.store.seed(fixture=True)
        self.owner, self.member, _, self.agent = [self.wb.store.authenticate(m["token"]) for m in seed["members"]]
        self.owner_token = seed["members"][0]["token"]
        self.member_token = seed["members"][1]["token"]
        self.client = self.app.test_client()

    def _hdr(self, token):
        return {"Authorization": f"Bearer {token}"}

    def _create_real_meeting_with_utterances(self, *, count=2, listen=False):
        self.wb.meeting_ask.sync_recipient()
        m = self.wb.create(self.owner, NewMeeting(title="合成双轨审校会议", data_scope="real"))
        seg_ids = []
        for i in range(1, count + 1):
            self.wb.utterance(self.owner, m["id"], Utterance(
                segment_id=f"seg-{i}",
                text=f"合成测试发言第{i}条：星桥网关对外宣称延迟低于十毫秒但未做压测。",
            ))
            seg_ids.append(f"manual:{self.owner['id']}:seg-{i}")
        if listen:
            with self.wb.store.transaction() as db:
                row = self.wb.store._get(db, "wb_meeting", m["id"])
                row["scene_gate"] = {"mode": "listen", "segment_id": seg_ids[0], "revision": 1, "quote_id": "q111111"}
                self.wb.store._put(db, "wb_meeting", m["id"], row)
        return m["id"], seg_ids

    def _seed_completed_audit(self, mid, seg_id, *, route="public", tier="P0"):
        with self.wb.store.transaction() as db:
            m = self.wb.store._get(db, "wb_meeting", mid)
            doc = {
                "meeting_id": mid,
                "project_id": m["project_id"],
                "generation": 1,
                "truncated_scope_note": None,
                "items": [{
                    "id": "ca-01",
                    "tier": tier,
                    "title": "星桥网关延迟低于10毫秒缺少压测依据",
                    "impact": "误导对外性能承诺",
                    "route": route,
                    "needed_evidence": "第三方压测报告",
                    "origins": ["open_claims", "adversarial_gaps"],
                    "source_refs": [{"segment_id": seg_id, "revision": 1}],
                    "number_warnings": [],
                    "disposition": "open",
                    "promoted_question_id": None,
                    "updated_at": time.time(),
                }],
            }
            self.wb.store._put(db, CLAIM_AUDIT_RECORD, mid, doc)
            m["claim_audit"] = {
                "state": "completed",
                "generation": 1,
                "fingerprint": "fp-1",
                "basis_stale": False,
                "p0_count": 1 if tier == "P0" else 0,
                "p1_count": 0 if tier == "P0" else 1,
                "unresolved_p0_count": 1 if tier == "P0" else 0,
                "updated_at": time.time(),
                "error_details": None,
            }
            self.wb.store._put(db, "wb_meeting", mid, m)

    def test_end_triggers_auto_audit_but_passive_archive_and_listen_skip(self):
        mid_work, _ = self._create_real_meeting_with_utterances()
        ended = self.wb.control(self.owner, mid_work, "end")
        self.assertEqual(ended["claim_audit"]["state"], "pending")

        # Update readiness blocks while claim_audit is pending
        self.assertFalse(self.wb.home(self.owner)["update_readiness"]["can_install"])

        # Summary pending blocks claim_audit_work; once summary is local_only/completed, claim_audit_work claims!
        self.assertIsNone(self.wb.claim_audit_work(self.agent))
        with self.wb.store.transaction() as db:
            m = self.wb.store._get(db, "wb_meeting", mid_work)
            m["summary"]["state"] = "local_only"
            self.wb.store._put(db, "wb_meeting", mid_work, m)
        work = self.wb.claim_audit_work(self.agent)
        self.assertIsNotNone(work)
        self.assertEqual(work["meeting"]["id"], mid_work)

        # Startup maintenance guard blocks when claim_audit.state == 'running'
        with self.wb.store.read_transaction() as db:
            self.assertFalse(_startup_scope_safe(db, self.wb.store.path))

        # Listen mode skips auto-audit on end, but allows explicit manual run
        mid_listen, _ = self._create_real_meeting_with_utterances(listen=True)
        ended_listen = self.wb.control(self.owner, mid_listen, "end")
        self.assertIsNone(ended_listen.get("claim_audit"))
        # Passive archive_meeting() must NOT auto-queue either
        self.wb.archive_meeting(mid_listen)
        snap = self.wb.snapshot(self.owner, mid_listen)
        self.assertIsNone(snap["meeting"].get("claim_audit"))
        # Explicit manual POST /claim-audit/run succeeds with 202
        resp = self.client.post(f"/live/v2/meetings/{mid_listen}/claim-audit/run",
                                json={"confirm_replace": False}, headers=self._hdr(self.owner_token))
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(resp.get_json()["state"], "pending")

    def test_single_transaction_promote_matrix_and_idempotency(self):
        for route, expected_need, web_req, query, expected_status in [
            ("public", "public", False, "", 400),
            ("mixed", "mixed", False, "", 400),
            ("internal", "internal", True, "", 400),
            ("public", "public", False, "网关 延迟 压测 标准", 201),
            ("mixed", "mixed", False, "网关 并发 压测 业界基线", 201),
            ("internal", "internal", False, "", 201),
            ("clarify", "internal", False, "", 201),
        ]:
            with self.subTest(route=route, web_req=web_req, query=query):
                mid, seg_ids = self._create_real_meeting_with_utterances()
                self.wb.control(self.owner, mid, "end")
                self._seed_completed_audit(mid, seg_ids[0], route=route)
                # Pre-insert an existing coordinator question with identical title to prove no silent reuse!
                with self.wb.store.transaction() as db:
                    m = self.wb.store._get(db, "wb_meeting", mid)
                    old_q = self.wb._new_question(
                        db, m, "星桥网关延迟低于10毫秒缺少压测依据",
                        [{"segment_id": seg_ids[0], "revision": 1}], origin="coordinator",
                    )
                    self.wb._save(db, m)
                resp = self.client.post(
                    f"/live/v2/meetings/{mid}/claim-audit/items/ca-01/promote",
                    json={
                        "expected_generation": 1,
                        "title": "星桥网关延迟低于10毫秒缺少压测依据",
                        "public_query": query,
                        "web_search_requested": web_req,
                    },
                    headers=self._hdr(self.owner_token),
                )
                self.assertEqual(resp.status_code, expected_status)
                if expected_status == 201:
                    body = resp.get_json()
                    q = body["question"]
                    self.assertNotEqual(q["id"], old_q["id"])
                    self.assertEqual(q["origin"], "claim_audit")
                    self.assertTrue(q["manual_requested"])
                    self.assertEqual(q["evidence_need"], expected_need)
                    self.assertEqual(body["item"]["disposition"], "promoted")
                    self.assertEqual(body["claim_audit"]["unresolved_p0_count"], 0)
                    # Verify NOT held by _automation_held even though meeting is ended (research_paused=True)
                    with self.wb.store.read_transaction() as db:
                        m_now = self.wb.store._get(db, "wb_meeting", mid)
                        self.assertTrue(m_now["research_paused"])
                        self.assertFalse(self.wb._automation_held(m_now, q))
                    # Idempotent second promote returns 200 with exact same question
                    replay = self.client.post(
                        f"/live/v2/meetings/{mid}/claim-audit/items/ca-01/promote",
                        json={
                            "expected_generation": 1,
                            "title": "星桥网关延迟低于10毫秒缺少压测依据",
                            "public_query": query,
                            "web_search_requested": web_req,
                        },
                        headers=self._hdr(self.owner_token),
                    )
                    self.assertEqual(replay.status_code, 200)
                    self.assertEqual(replay.get_json()["question"]["id"], q["id"])

    def test_cross_cutting_security_revocation_deletion_recovery_stale_and_acl(self):
        mid, seg_ids = self._create_real_meeting_with_utterances()
        self.wb.control(self.owner, mid, "end")
        self._seed_completed_audit(mid, seg_ids[0], route="internal")

        # Non-owner receives 403 on claim-audit endpoints and stripped snapshot metadata/activity
        self.assertEqual(
            self.client.get(f"/live/v2/meetings/{mid}/claim-audit", headers=self._hdr(self.member_token)).status_code,
            403,
        )
        member_snap = self.wb.snapshot(self.member, mid)
        self.assertNotIn("claim_audit", member_snap["meeting"])
        self.assertNotIn("claim_audit_enabled", member_snap["capabilities"])
        self.assertFalse(any(ev.get("type", "").startswith("claim_audit.") for ev in member_snap["activity"]))

        # Ack item -> confirm_replace required before re-run
        ack = self.client.post(
            f"/live/v2/meetings/{mid}/claim-audit/items/ca-01/action",
            json={"action": "ack", "expected_generation": 1},
            headers=self._hdr(self.owner_token),
        )
        self.assertEqual(ack.status_code, 200)
        self.assertEqual(ack.get_json()["item"]["disposition"], "ack")
        self.assertEqual(
            self.client.post(f"/live/v2/meetings/{mid}/claim-audit/run",
                             json={"confirm_replace": False}, headers=self._hdr(self.owner_token)).status_code,
            409,
        )

        # Promote internal item, then correct transcript -> audit becomes basis_stale,
        # promoted question becomes needs_review (NOT superseded)!
        promo = self.client.post(
            f"/live/v2/meetings/{mid}/claim-audit/items/ca-01/promote",
            json={"expected_generation": 1, "title": "合成审校转化问题", "public_query": "", "web_search_requested": False},
            headers=self._hdr(self.owner_token),
        )
        self.assertEqual(promo.status_code, 201)
        qid = promo.get_json()["question"]["id"]

        self.wb.correct_transcript(self.owner, mid, seg_ids[0], TranscriptCorrection(
            expected_revision=1, text="合成更正后原话：星桥网关已完成全量压测。"
        ))
        with self.wb.store.read_transaction() as db:
            q_after = self.wb.store._get(db, "wb_question", qid)
            m_after = self.wb.store._get(db, "wb_meeting", mid)
        self.assertEqual(q_after["state"], "needs_review")
        self.assertTrue(m_after["claim_audit"]["basis_stale"])

        # Re-run with confirm_replace=True, claim running, test recover() -> outcome_unknown
        self.wb.run_claim_audit(self.owner, mid, confirm_replace=True)
        with self.wb.store.transaction() as db:
            m = self.wb.store._get(db, "wb_meeting", mid)
            m["summary"]["state"] = "completed"
            self.wb.store._put(db, "wb_meeting", mid, m)
        self.assertIsNotNone(self.wb.claim_audit_work(self.agent))
        self.wb.recover(publish=False)
        with self.wb.store.read_transaction() as db:
            self.assertEqual(self.wb.store._get(db, "wb_meeting", mid)["claim_audit"]["state"], "outcome_unknown")

        # Permission revocation stops pending audit
        self.wb.run_claim_audit(self.owner, mid, confirm_replace=True)
        self.wb.permissions(self.owner, mid, MeetingPermissions(model=False, search=False, auto_search=False))
        with self.wb.store.read_transaction() as db:
            self.assertEqual(self.wb.store._get(db, "wb_meeting", mid)["claim_audit"]["state"], "permission_revoked")

        # Phase-1 delete fence wipes wb_claim_audit row immediately
        self.wb.delete_meeting(self.owner, mid, mid)
        with self.wb.store.read_transaction() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM records WHERE kind=? AND id=?", (CLAIM_AUDIT_RECORD, mid)).fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM records WHERE kind='wb_meeting' AND id=?", (mid,)).fetchone())

    def test_p1_and_p2_fixes_read_tx_single_before_request_usage_meta_split_tier_and_diagnostics(self):
        # P2-3 & P2-4 constants & diagnostics
        self.assertEqual(STAGE3_MAX_CANDIDATES, 60)
        self.assertEqual(STAGES.get("claim_audit"), "风险审校")
        diag = describe_failure(OutputValidationError([{"field": "groups", "code": "missing"}]), "claim_audit")
        self.assertEqual(diag["stage"], "claim_audit")
        self.assertTrue(diag.get("message", "").startswith("风险审校未通过校验："))

        # P1-3: _usage_meta tags audit=True as claim_audit
        tm = TextModel(None, ModelService(provider="openai_compatible", base_url="http://127.0.0.1:9999/v1", name="m", api_key="k"))
        meta = tm._usage_meta(time.monotonic(), audit=True)
        self.assertEqual(meta["stage"], "claim_audit")

        # P1-1: check_claim_audit_work(dispatch=None) uses read_transaction (0 write transactions)
        mid, _ = self._create_real_meeting_with_utterances(count=2)
        self.wb.control(self.owner, mid, "end")
        with self.wb.store.transaction() as db:
            m = self.wb.store._get(db, "wb_meeting", mid)
            m["summary"]["state"] = "completed"
            self.wb.store._put(db, "wb_meeting", mid, m)
        work = self.wb.claim_audit_work(self.agent)
        self.assertIsNotNone(work)
        write_tx_calls = 0
        orig_tx = self.wb.store.transaction

        def counting_tx(*args, **kwargs):
            nonlocal write_tx_calls
            write_tx_calls += 1
            return orig_tx(*args, **kwargs)

        with patch.object(self.wb.store, "transaction", side_effect=counting_tx):
            self.wb.check_claim_audit_work(self.agent, work, dispatch=None)
        self.assertEqual(write_tx_calls, 0)

        # P1-1 & P1-3: _structured calls before_request once per attempt when before_dispatch is set,
        # and malformed JSON preserves raw snippet on previous_response for repair attempt
        before_calls = 0
        seen_prompts = []

        def count_before():
            nonlocal before_calls
            before_calls += 1

        def fake_call(system, content, **kwargs):
            seen_prompts.append(content)
            if kwargs.get("before_request"):
                kwargs["before_request"]()
            if len(seen_prompts) == 1:
                raise json.JSONDecodeError("malformed audit json", "{broken_json_snippet", 0)
            return {"items": []}

        with patch.object(tm, "call", side_effect=fake_call):
            out = tm._structured(
                "sys",
                {"transcript": []},
                AuditDiscoveryOutput,
                audit=True,
                before_request=count_before,
                before_dispatch=lambda: None,
            )
        self.assertEqual(out.items, [])
        self.assertEqual(before_calls, 2)  # exactly 1 per attempt (NOT 2 per attempt!)
        self.assertEqual(seen_prompts[1].get("previous_response"), "{broken_json_snippet")

        # P2-4: split_overmerged_group secondary medium subcluster must NOT inherit P0
        segs = [
            {"id": "seg-1", "revision": 1, "text": "星桥网关存在越权漏洞未隔离。", "audio_start_ms": 1000, "source": "microphone", "event_seq": 1},
            {"id": "seg-2", "revision": 1, "text": "云海存储计划下月例行巡检。", "audio_start_ms": 900000, "source": "microphone", "event_seq": 2},
        ]
        model = _FakeAuditModel(
            open_responses=[{"items": [
                {"s": "S1", "related_s": [], "severity": "high", "object": "星桥网关越权", "title": "星桥网关存在越权漏洞未隔离", "impact": "安全红线", "route": "internal", "needed_evidence": "渗透测试报告"},
                {"s": "S2", "related_s": [], "severity": "medium", "object": "云海存储巡检", "title": "云海存储下月例行巡检方案未明确", "impact": "运维排期", "route": "clarify", "needed_evidence": "巡检清单"},
            ]}],
            gap_responses=[{"items": []}],
            stage3_responses=[{
                "groups": [{
                    "primary": "C1",
                    "members": ["C1", "C2"],
                    "tier": "P0",
                    "title": "合并后的高危项",
                    "impact": "严重影响",
                    "route": "internal",
                    "needed_evidence": "原始报告",
                    "live_research_worthy": False,
                }],
                "dropped_ids": [],
            }],
        )
        res = run_claim_audit_pipeline(model, segs, meeting_id="m-split-tier")
        self.assertEqual(len(res["items"]), 2)
        tiers_by_title = {it["title"]: it["tier"] for it in res["items"]}
        self.assertEqual(tiers_by_title["星桥网关存在越权漏洞未隔离"], "P0")
        self.assertEqual(tiers_by_title["云海存储下月例行巡检方案未明确"], "P1")

    def test_runtime_tick_cross_meeting_summary_preempts_claim_audit_and_reap_workers_outcome_unknown(self):
        mid_a, _ = self._create_real_meeting_with_utterances(count=2)
        mid_b, _ = self._create_real_meeting_with_utterances(count=2)
        self.wb.control(self.owner, mid_a, "end")
        self.wb.control(self.owner, mid_b, "end")
        # Meeting A: summary already completed -> claim_audit=pending
        # Meeting B: summary=pending -> MUST strictly preempt Meeting A's claim_audit on summary_pool!
        with self.wb.store.transaction() as db:
            ma = self.wb.store._get(db, "wb_meeting", mid_a)
            ma["summary"]["state"] = "completed"
            ma["claim_audit"]["state"] = "pending"
            self.wb.store._put(db, "wb_meeting", mid_a, ma)

        dispatched = []

        class _DummyModel:
            pass

        runtime = WorkbenchRuntime(self.wb, model=_DummyModel())
        try:
            def fake_submit(pool, kind, fn, actor, work, service):
                dispatched.append((kind, work["meeting"]["id"]))
                fut = Future()
                runtime.worker_tasks[fut] = (kind, actor, work)
                return fut

            with patch.object(runtime, "_submit_worker", side_effect=fake_submit):
                runtime._tick()
                self.assertEqual(dispatched, [("summary", mid_b)])
                # While B's summary future is unfinished, a second tick must NOT submit A's claim_audit
                runtime._tick()
                self.assertEqual(dispatched, [("summary", mid_b)])

                # Complete B's summary -> next tick dispatches A's claim_audit
                runtime.summary_job.set_result(None)
                with self.wb.store.transaction() as db:
                    mb = self.wb.store._get(db, "wb_meeting", mid_b)
                    mb["summary"]["state"] = "completed"
                    self.wb.store._put(db, "wb_meeting", mid_b, mb)
                runtime._tick()
                self.assertEqual(dispatched, [("summary", mid_b), ("claim_audit", mid_a)])

                # Simulate uncaught worker exception on A's claim_audit future -> _reap_workers marks outcome_unknown
                runtime.summary_job.set_exception(RuntimeError("simulated persistence crash"))
                runtime._reap_workers()
                with self.wb.store.read_transaction() as db:
                    ma_after = self.wb.store._get(db, "wb_meeting", mid_a)
                self.assertEqual(ma_after["claim_audit"]["state"], "outcome_unknown")
        finally:
            runtime.close()


if __name__ == "__main__":
    unittest.main()
