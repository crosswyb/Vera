"""Unit tests for V3.1 Phase B pure memory evolution kernel (`live/memory_evolution.py`).

Covers M01-M09, M15, M20-M21, M25-M29, M38 (F2 pure helpers), M40-M45, and M55 (F5).
100% synthetic fixtures; zero external DB, network, or private data dependencies.
"""

from __future__ import annotations

import itertools
import json
import unittest

from live.memory_evolution import (
     ContextTargetBinding,
    DEFAULT_CONTEXT_MAX_BYTES,
    EvidenceRef,
    FactChange,
    InvalidationTombstone,
    LookupTarget,
    MemoryFact,
    PrecursorHint,
    Qualifier,
    TopicTurn,
    V10_ALLOWED_STORED_STATUSES,
    WorkItemFields,
    adapt_v10_entry,
    apply_correction,
    build_context,
    compute_v10_retirement_patch,
    count_independent_sources,
    is_evolution_enabled,
    normalize_aspect_key,
    parse_v11_candidates,
    phonetic_skeleton_variants,
    plan_source_invalidation,
    rebind_dependent_claims,
    rebind_evidence,
    resolve_issue,
    resolve_source_root,
    select_candidates,
    select_resolved_ask_cards,
    toneless_pinyin_variants,
)


def _ev(meeting_id: str, segment_id: str, quote: str, *, seq: int = 1, rev: int = 1, speaker: str | None = None) -> EvidenceRef:
    return EvidenceRef(
        ref="q1",
        meeting_id=meeting_id,
        segment_id=segment_id,
        revision=rev,
        event_seq=seq,
        quote=quote,
        speaker=speaker,
    )


def _starbridge_e1_to_e6() -> list[MemoryFact]:
    """Synthetic Starbridge (星桥) 6-meeting timeline from V3.1 §1.1."""
    e1 = MemoryFact(
        id="e1-v1",
        project_id="domain-a",
        initiative_id="star",
        issue_id="star-prod-capacity",
        kind="decision",
        modality="proposed",
        scope="production",
        aspect_key="equipment_quantity",
        value="两台",
        numeric_value=2,
        unit="台",
        occurred_at="2026-11-01T10:00:00+08:00",
        known_at="2026-11-01T11:00:00+08:00",
        source_root="rec-e1",
        subject="星桥生产环境服务器",
        evidence=(_ev("m1", "s4", "先按两台估一下，等评审。", seq=4),),
        evidence_ids=("q1",),
    )
    e2 = MemoryFact(
        id="e2-v1",
        project_id="domain-a",
        initiative_id="star",
        issue_id="star-prod-capacity",
        kind="decision",
        modality="confirmed",
        scope="production",
        aspect_key="equipment_quantity",
        value="两台",
        numeric_value=2,
        unit="台",
        qualifiers=(
            Qualifier(role="reconsideration", text="压测不过再议", evidence_ids=("q1",), trigger_key="load_test"),
        ),
        occurred_at="2026-11-08T14:00:00+08:00",
        effective_from="2026-11-08T14:00:00+08:00",
        known_at="2026-11-08T15:00:00+08:00",
        source_root="rec-e2",
        subject="星桥生产环境服务器",
        evidence=(_ev("m2", "s9", "生产环境就定两台，压测不过再议。", seq=9),),
        evidence_ids=("q1",),
    )
    e3 = MemoryFact(
        id="e3-v1",
        project_id="domain-a",
        initiative_id="star",
        issue_id="star-prod-capacity",
        kind="decision",
        modality="qualified",
        scope="production",
        aspect_key="equipment_quantity",
        value="昨晚压测没过",
        qualifiers=(
            Qualifier(role="risk", text="昨晚压测没过", evidence_ids=("q1",), trigger_key="load_test"),
        ),
        changes=(FactChange(relation="supplement", target="e2-v1", aspect_key="equipment_quantity"),),
        occurred_at="2026-11-15T09:30:00+08:00",
        effective_from="2026-11-15T09:30:00+08:00",
        known_at="2026-11-15T10:15:00+08:00",
        source_root="rec-e3",
        subject="星桥生产环境服务器",
        evidence=(_ev("m3", "s3", "昨晚压测没过。", seq=3),),
        evidence_ids=("q1",),
    )
    e4 = MemoryFact(
        id="e4-v1",
        project_id="domain-a",
        initiative_id="star",
        issue_id="star-prod-capacity",
        kind="decision",
        modality="proposed",
        scope="production",
        aspect_key="equipment_quantity",
        value="四台",
        numeric_value=4,
        unit="台",
        occurred_at="2026-11-20T16:00:00+08:00",
        known_at="2026-11-20T16:45:00+08:00",
        source_root="rec-e4",
        subject="星桥生产环境服务器",
        evidence=(_ev("m4", "s11", "要不直接买四台？", seq=11),),
        evidence_ids=("q1",),
    )
    e5 = MemoryFact(
        id="e5-v1",
        project_id="domain-a",
        initiative_id="star",
        issue_id="star-prod-capacity",
        kind="decision",
        modality="confirmed",
        scope="production",
        aspect_key="equipment_quantity",
        value="三台",
        numeric_value=3,
        unit="台",
        qualifiers=(
            Qualifier(role="requirement", text="保留扩容位", evidence_ids=("q1",)),
        ),
        changes=(
            FactChange(relation="replace", target="e2-v1", aspect_key="equipment_quantity"),
        ),
        reason="上次压测未过",
        occurred_at="2026-11-25T14:30:00+08:00",
        effective_from="2026-11-25T14:30:00+08:00",
        known_at="2026-11-25T15:10:00+08:00",
        source_root="rec-e5",
        subject="星桥生产环境服务器",
        evidence=(_ev("m5", "s18", "因为上次压测没过，生产环境最终改为三台，留扩容位。", seq=41, rev=2),),
        evidence_ids=("q1",),
    )
    e6_arrived = MemoryFact(
        id="e6-v1-arrived",
        project_id="domain-a",
        initiative_id="star",
        issue_id="star-prod-capacity",
        kind="work_item",
        modality="progress",
        scope="production",
        aspect_key="equipment_quantity",
        value="三台已经到货",
        numeric_value=3,
        unit="台",
        occurred_at="2026-12-05T10:00:00+08:00",
        known_at="2026-12-05T11:00:00+08:00",
        source_root="rec-e6",
        subject="星桥生产环境服务器",
        work_item=WorkItemFields(
            deliverable="星桥生产服务器",
            batch="batch-1",
            stage="arrived",
            completion_evidence_ids=("q1",),
        ),
        evidence=(_ev("m6", "s5", "三台已经到货，下周交付组安排部署。", seq=5),),
        evidence_ids=("q1",),
    )
    e6_scheduled = MemoryFact(
        id="e6-v1-scheduled",
        project_id="domain-a",
        initiative_id="star",
        issue_id="star-prod-capacity",
        kind="work_item",
        modality="progress",
        scope="production",
        aspect_key="equipment_quantity",
        value="交付组安排部署",
        occurred_at="2026-12-05T10:01:00+08:00",
        known_at="2026-12-05T11:00:00+08:00",
        source_root="rec-e6",
        subject="星桥生产环境服务器",
        work_item=WorkItemFields(
            deliverable="星桥生产服务器",
            batch="batch-1",
            assignee="交付组",
            stage="scheduled",
        ),
        evidence=(_ev("m6", "s5", "三台已经到货，下周交付组安排部署。", seq=6),),
        evidence_ids=("q1",),
    )
    return [e1, e2, e3, e4, e5, e6_arrived, e6_scheduled]


class MemoryEvolutionCoreTests(unittest.TestCase):
    def test_m01_and_m05_starbridge_e1_to_e6_progressive_evolution(self) -> None:
        timeline = _starbridge_e1_to_e6()
        e1, e2, e3, e4, e5, e6_arr, e6_sched = timeline

        # Step 1 (E1): Estimate only -> proposed_or_unsupported
        r1 = resolve_issue([e1], issue_id="star-prod-capacity", aspect_key="equipment_quantity", scope="production")
        self.assertEqual(r1.status, "proposed_or_unsupported")
        self.assertIsNone(r1.current_value)
        self.assertFalse(r1.allow_proactive_use)
        self.assertEqual([p.value for p in r1.proposals], ["两台"])

        # Step 2 (E1..E2): Confirmed 2 units with reconsideration clause
        r2 = resolve_issue([e1, e2], issue_id="star-prod-capacity", aspect_key="equipment_quantity", scope="production")
        self.assertEqual(r2.status, "active")
        self.assertEqual(r2.current_value, "两台")
        self.assertEqual(r2.current_numeric_value, 2)
        self.assertTrue(r2.allow_proactive_use)
        self.assertIn("压测不过再议", [q.text for q in r2.qualifiers])

        # Step 3 (E1..E3, M05): Load-test failure triggers reconsideration -> conditional, blocks unconditional execution!
        r3 = resolve_issue([e1, e2, e3], issue_id="star-prod-capacity", aspect_key="equipment_quantity", scope="production")
        self.assertEqual(r3.status, "conditional")
        self.assertIsNone(r3.current_value)
        self.assertIsNotNone(r3.active_fact)
        assert r3.active_fact is not None
        self.assertEqual(r3.active_fact.value, "两台")
        self.assertEqual(r3.reconsideration_reasons, ("昨晚压测没过",))
        self.assertFalse(r3.allow_proactive_use)
        self.assertTrue(r3.allow_condition_alert)

        # Step 4 (E1..E4): Proposal for 4 units does NOT replace E2
        r4 = resolve_issue([e1, e2, e3, e4], issue_id="star-prod-capacity", aspect_key="equipment_quantity", scope="production")
        self.assertEqual(r4.status, "conditional")
        self.assertIsNone(r4.current_value)
        self.assertEqual([p.value for p in r4.proposals], ["两台", "四台"])

        # Step 5 (E1..E5): Confirmed replacement to 3 units with reason & expansion headroom qualifier
        r5 = resolve_issue([e1, e2, e3, e4, e5], issue_id="star-prod-capacity", aspect_key="equipment_quantity", scope="production")
        self.assertEqual(r5.status, "active")
        self.assertEqual(r5.current_value, "三台")
        self.assertEqual(r5.current_numeric_value, 3)
        self.assertTrue(r5.allow_proactive_use)
        assert r5.active_fact is not None
        self.assertEqual(r5.active_fact.reason, "上次压测未过")
        self.assertIn("保留扩容位", [q.text for q in r5.qualifiers])
        self.assertEqual([h.id for h in r5.historical_facts], ["e2-v1"])

        # Step 6 (E1..E6): Arrived + scheduled progress both retained; deployment/acceptance NOT fabricated
        r6 = resolve_issue(timeline, issue_id="star-prod-capacity", aspect_key="equipment_quantity", scope="production")
        self.assertEqual(r6.status, "active")
        self.assertEqual(r6.current_value, "三台")
        stages = [p.stage for p in r6.progress_items]
        self.assertEqual(stages, ["arrived", "scheduled"])
        self.assertNotIn("deployed", stages)
        self.assertNotIn("accepted", stages)

        # Replay at Nov 10 with all E1..E6 in store must exclude future facts E3..E6
        r_replay = resolve_issue(
            timeline,
            issue_id="star-prod-capacity",
            aspect_key="equipment_quantity",
            scope="production",
            known_at="2026-11-10T12:00:00+08:00",
            purpose="replay",
        )
        self.assertEqual(r_replay.status, "active")
        self.assertEqual(r_replay.current_value, "两台")
        self.assertEqual(r_replay.progress_items, ())

    def test_m02_same_meeting_cross_month_and_out_of_order_replacement(self) -> None:
        # 1. Same-meeting mid-discussion correction via event_seq
        sm_early = MemoryFact(
            id="sm-1",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-prod-capacity",
            modality="confirmed",
            scope="production",
            aspect_key="equipment_quantity",
            value="两台",
            numeric_value=2,
            unit="台",
            occurred_at="2026-11-08T10:05:00+08:00",
            effective_from="2026-11-08T10:05:00+08:00",
            known_at="2026-11-08T11:00:00+08:00",
            source_root="rec-sm",
            evidence=(_ev("m-same", "s2", "生产先定两台。", seq=2),),
        )
        sm_late = MemoryFact(
            id="sm-2",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-prod-capacity",
            modality="confirmed",
            scope="production",
            aspect_key="equipment_quantity",
            value="三台",
            numeric_value=3,
            unit="台",
            changes=(FactChange(relation="replace", target=None, aspect_key="equipment_quantity"),),
            occurred_at="2026-11-08T10:40:00+08:00",
            effective_from="2026-11-08T10:40:00+08:00",
            known_at="2026-11-08T11:00:00+08:00",
            source_root="rec-sm",
            evidence=(_ev("m-same", "s19", "生产最终改为三台。", seq=19),),
        )
        res_same = resolve_issue([sm_early, sm_late], issue_id="star-prod-capacity", aspect_key="equipment_quantity", scope="production")
        self.assertEqual(res_same.status, "active")
        self.assertEqual(res_same.current_value, "三台")
        self.assertEqual([h.id for h in res_same.historical_facts], ["sm-1"])

        # 2. Out-of-order import: newer meeting imported first with pending_precursor, older meeting backfilled later
        newer_first = MemoryFact(
            id="ooo-new",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-prod-capacity",
            modality="confirmed",
            scope="production",
            aspect_key="equipment_quantity",
            value="三台",
            numeric_value=3,
            unit="台",
            pending_precursor=PrecursorHint(value="两台", numeric_value=2, unit="台", scope="production"),
            occurred_at="2026-12-02T14:00:00+08:00",
            effective_from="2026-12-02T14:00:00+08:00",
            known_at="2026-12-02T15:00:00+08:00",
            source_root="rec-dec",
            evidence=(_ev("m-dec", "s8", "生产环境从两台改为三台。", seq=8),),
        )
        # Before older meeting arrives: active 3 units
        res_before_backfill = resolve_issue([newer_first], issue_id="star-prod-capacity", aspect_key="equipment_quantity", scope="production")
        self.assertEqual(res_before_backfill.status, "active")
        self.assertEqual(res_before_backfill.current_value, "三台")

        older_backfilled = MemoryFact(
            id="ooo-old",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-prod-capacity",
            modality="confirmed",
            scope="production",
            aspect_key="equipment_quantity",
            value="两台",
            numeric_value=2,
            unit="台",
            occurred_at="2026-11-05T14:00:00+08:00",
            effective_from="2026-11-05T14:00:00+08:00",
            known_at="2026-12-06T10:00:00+08:00",
            source_root="rec-nov",
            evidence=(_ev("m-nov", "s4", "生产环境定为两台。", seq=4),),
        )
        res_after_backfill = resolve_issue(
            [newer_first, older_backfilled],
            issue_id="star-prod-capacity",
            aspect_key="equipment_quantity",
            scope="production",
        )
        self.assertEqual(res_after_backfill.status, "active")
        self.assertEqual(res_after_backfill.current_value, "三台")
        self.assertEqual([h.id for h in res_after_backfill.historical_facts], ["ooo-old"])

    def test_m03_proposal_and_negation_do_not_replace(self) -> None:
        base_two = _starbridge_e1_to_e6()[1]  # e2-v1: confirmed 两台
        cmap = {
            "c1": ContextTargetBinding(
                local_ref="c1",
                project_id="domain-a",
                initiative_id="star",
                issue_id="star-prod-capacity",
                target_version_id="e2-v1",
                target_pipeline=11,
                subject="星桥生产环境服务器",
                aspect_key="equipment_quantity",
                scope="production",
                value="两台",
                numeric_value=2,
                unit="台",
            )
        }
        segments = {
            1: "要不要改三台？",
            2: "不改三台了，维持原方案。",
        }
        raw_payload = {
            "entries": [
                # Model wrongly tries to emit confirmed replace on question
                {
                    "kind": "decision",
                    "modality": "confirmed",
                    "subject": "星桥生产环境服务器",
                    "scope": "production",
                    "aspect_key": "equipment_quantity",
                    "value": "三台",
                    "numeric_value": 3,
                    "unit": "台",
                    "changes": [{"relation": "replace", "target": "c1", "aspect_key": "equipment_quantity"}],
                    "evidence_ids": [1],
                },
                # Model emits proposed with replace relation -> relation stripped, stored as proposed
                {
                    "kind": "decision",
                    "modality": "proposed",
                    "subject": "星桥生产环境服务器",
                    "scope": "production",
                    "aspect_key": "equipment_quantity",
                    "value": "三台",
                    "numeric_value": 3,
                    "unit": "台",
                    "changes": [{"relation": "replace", "target": "c1", "aspect_key": "equipment_quantity"}],
                    "evidence_ids": [1],
                },
                # Model wrongly tries to emit confirmed replace to 3 units on "不改三台了"
                {
                    "kind": "decision",
                    "modality": "confirmed",
                    "subject": "星桥生产环境服务器",
                    "scope": "production",
                    "aspect_key": "equipment_quantity",
                    "value": "三台",
                    "numeric_value": 3,
                    "unit": "台",
                    "changes": [{"relation": "replace", "target": "c1", "aspect_key": "equipment_quantity"}],
                    "evidence_ids": [2],
                },
            ]
        }
        outcomes = parse_v11_candidates(
            raw_payload,
            segments,
            project_id="domain-a",
            meeting_id="m-m03",
            source_root="rec-m03",
            context_map=cmap,
            initiative_id="star",
            occurred_at="2026-11-12T10:00:00+08:00",
            known_at="2026-11-12T11:00:00+08:00",
        )
        self.assertEqual(outcomes[0].status, "rejected")
        self.assertEqual(outcomes[0].reject_code, "proposal_marked_confirmed")
        self.assertEqual(outcomes[1].status, "accepted")
        assert outcomes[1].fact is not None
        self.assertEqual(outcomes[1].fact.modality, "proposed")
        self.assertEqual(outcomes[1].fact.changes, ())
        self.assertEqual(outcomes[1].fact.proposed_intent, "replace")
        self.assertEqual(outcomes[2].status, "rejected")
        self.assertEqual(outcomes[2].reject_code, "negated_change_misclassified")

        res = resolve_issue(
            [base_two, outcomes[1].fact],
            issue_id="star-prod-capacity",
            aspect_key="equipment_quantity",
            scope="production",
        )
        self.assertEqual(res.status, "active")
        self.assertEqual(res.current_value, "两台")
        self.assertEqual([p.value for p in res.proposals], ["三台"])

    def test_m04_multi_segment_conditions_retracted_middle_and_partial_scope_update(self) -> None:
        # Part A: S12 ("可自动审核") + S27 ("仅限低风险订单") + S41 ("超 50 万元仍需人工复核")
        f_s12 = MemoryFact(
            id="audit-base",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-order-review",
            kind="rule",
            modality="confirmed",
            scope="production",
            aspect_key="review_policy",
            value="可自动审核",
            occurred_at="2026-11-10T10:00:00+08:00",
            effective_from="2026-11-10T10:00:00+08:00",
            known_at="2026-11-10T11:00:00+08:00",
            source_root="rec-audit",
            evidence=(_ev("m-audit", "s12", "订单可自动审核。", seq=12),),
        )
        f_s27 = MemoryFact(
            id="audit-s27",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-order-review",
            kind="rule",
            modality="confirmed",
            scope="production",
            aspect_key="review_policy",
            value="可自动审核",
            qualifiers=(Qualifier(role="condition", text="仅限低风险订单", evidence_ids=("q1",)),),
            changes=(FactChange(relation="supplement", target="audit-base", aspect_key="review_policy"),),
            occurred_at="2026-11-10T10:05:00+08:00",
            effective_from="2026-11-10T10:05:00+08:00",
            known_at="2026-11-10T11:00:00+08:00",
            source_root="rec-audit",
            evidence=(_ev("m-audit", "s27", "仅限低风险订单。", seq=27),),
        )
        f_s41 = MemoryFact(
            id="audit-s41",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-order-review",
            kind="rule",
            modality="confirmed",
            scope="production",
            aspect_key="review_policy",
            value="可自动审核",
            qualifiers=(Qualifier(role="exception", text="超 50 万元仍需人工复核", evidence_ids=("q1",)),),
            changes=(FactChange(relation="supplement", target="audit-base", aspect_key="review_policy"),),
            occurred_at="2026-11-10T10:12:00+08:00",
            effective_from="2026-11-10T10:12:00+08:00",
            known_at="2026-11-10T11:00:00+08:00",
            source_root="rec-audit",
            evidence=(_ev("m-audit", "s41", "超 50 万元仍需人工复核。", seq=41),),
        )
        res_full = resolve_issue([f_s12, f_s27, f_s41], issue_id="star-order-review", aspect_key="review_policy", scope="production")
        self.assertEqual(res_full.status, "active")
        self.assertEqual({q.text for q in res_full.qualifiers}, {"仅限低风险订单", "超 50 万元仍需人工复核"})

        # Deleting middle segment s27 MUST pause unconditional "可自动审核" generalization!
        res_missing_s27 = resolve_issue(
            [f_s12, f_s27, f_s41],
            issue_id="star-order-review",
            aspect_key="review_policy",
            scope="production",
            retracted_sources={"s27"},
        )
        self.assertEqual(res_missing_s27.status, "conditional")
        self.assertIsNone(res_missing_s27.current_value)
        self.assertFalse(res_missing_s27.conditions_complete)
        self.assertFalse(res_missing_s27.allow_proactive_use)

        # Part B: "生产三台、测试一台，均保留扩容位" -> "生产四台，其余不变"
        prod_3 = MemoryFact(
            id="p3",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-capacity",
            modality="confirmed",
            scope="production",
            aspect_key="equipment_quantity",
            value="三台",
            numeric_value=3,
            unit="台",
            qualifiers=(Qualifier(role="requirement", text="保留扩容位", evidence_ids=("q1",)),),
            occurred_at="2026-11-01T10:00:00+08:00",
            effective_from="2026-11-01T10:00:00+08:00",
            source_root="rec-1",
            evidence=(_ev("m-cap1", "s1", "生产三台、测试一台，均保留扩容位。"),),
        )
        test_1 = MemoryFact(
            id="t1",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-capacity",
            modality="confirmed",
            scope="testing",
            aspect_key="equipment_quantity",
            value="一台",
            numeric_value=1,
            unit="台",
            qualifiers=(Qualifier(role="requirement", text="保留扩容位", evidence_ids=("q1",)),),
            occurred_at="2026-11-01T10:00:00+08:00",
            effective_from="2026-11-01T10:00:00+08:00",
            source_root="rec-1",
            evidence=(_ev("m-cap1", "s1", "生产三台、测试一台，均保留扩容位。"),),
        )
        prod_4 = MemoryFact(
            id="p4",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-capacity",
            modality="confirmed",
            scope="production",
            aspect_key="equipment_quantity",
            value="四台",
            numeric_value=4,
            unit="台",
            changes=(FactChange(relation="replace", target="p3", aspect_key="equipment_quantity"),),
            inherit_qualifiers_from="p3",
            occurred_at="2026-11-05T10:00:00+08:00",
            effective_from="2026-11-05T10:00:00+08:00",
            source_root="rec-2",
            evidence=(_ev("m-cap2", "s2", "生产改为四台，其余不变。"),),
        )
        res_prod = resolve_issue([prod_3, test_1, prod_4], issue_id="star-capacity", aspect_key="equipment_quantity", scope="production")
        res_test = resolve_issue([prod_3, test_1, prod_4], issue_id="star-capacity", aspect_key="equipment_quantity", scope="testing")
        self.assertEqual(res_prod.status, "active")
        self.assertEqual(res_prod.current_value, "四台")
        self.assertIn("保留扩容位", [q.text for q in res_prod.qualifiers])
        self.assertIn("p3", res_prod.dependency_version_ids)
        self.assertEqual(res_test.status, "active")
        self.assertEqual(res_test.current_value, "一台")

        # If original evidence m-cap1 is lost, "其余不变" must NOT fabricate concrete qualifiers
        res_prod_lost_orig = resolve_issue(
            [prod_3, prod_4],
            issue_id="star-capacity",
            aspect_key="equipment_quantity",
            scope="production",
            retracted_sources={"m-cap1"},
        )
        self.assertEqual(res_prod_lost_orig.status, "conditional")
        self.assertFalse(res_prod_lost_orig.conditions_complete)
        self.assertIsNone(res_prod_lost_orig.current_value)

    def test_m06_cross_initiative_and_business_action_hard_exclusions(self) -> None:
        targets = [
            LookupTarget(
                target_id="cedar-accept",
                project_id="domain-a",
                initiative_id="cedar",
                initiative_name="青杉",
                issue_id="cedar-proto-accept",
                subject="样机",
                aspect_key="acceptance_rule",
                action="样机验收",
                confirmed_aliases=("试制机交验",),
                value="连续 72 小时零故障通过验收",
            ),
            LookupTarget(
                target_id="whale-accept",
                project_id="domain-a",
                initiative_id="whale",
                initiative_name="蓝鲸",
                issue_id="whale-proto-accept",
                subject="样机",
                aspect_key="acceptance_rule",
                action="样机验收",
                value="连续 24 小时满载通过验收",
            ),
        ]
        # 1. Ask about 蓝鲸样机验收 -> 青杉 MUST be hard-excluded and absent from context catalog
        sel_whale = select_candidates("蓝鲸样机验收标准是什么", targets, project_id="domain-a")
        self.assertEqual(sel_whale.level, "exact")
        self.assertEqual(sel_whale.initiative_id, "whale")
        self.assertEqual([h.target.target_id for h in sel_whale.matched], ["whale-accept"])
        self.assertIn(("cedar-accept", "initiative_conflict"), [(e.target_id, e.exclude_reason) for e in sel_whale.excluded])

        ctx_whale = build_context(sel_whale, targets, project_id="domain-a", recipient_id="rec-deepseek")
        self.assertEqual(ctx_whale.included_ids, ("whale-accept",))
        self.assertNotIn("青杉", ctx_whale.serialized)
        self.assertNotIn("72", ctx_whale.serialized)

        # 2. Ask about 青杉样机维修 -> 青杉样机验收规则 MUST be hard-excluded by action_conflict!
        sel_repair = select_candidates("青杉样机维修流程怎么走", targets, project_id="domain-a")
        self.assertEqual(sel_repair.matched, ())
        self.assertIn(("cedar-accept", "action_conflict"), [(e.target_id, e.exclude_reason) for e in sel_repair.excluded])

        # 3. Confirmed unique equivalence alias "青杉试制机交验" matches exact
        sel_equiv = select_candidates("青杉试制机交验要求", targets, project_id="domain-a")
        self.assertEqual(sel_equiv.level, "exact")
        self.assertEqual([h.target.target_id for h in sel_equiv.matched], ["cedar-accept"])

    def test_m07_near_homophone_probable_then_contract_code_exact_with_action_check(self) -> None:
        self.assertEqual(phonetic_skeleton_variants("星桥"), phonetic_skeleton_variants("新桥"))
        targets = [
            LookupTarget(
                target_id="star-prod-cap",
                project_id="domain-a",
                initiative_id="star",
                initiative_name="星桥",
                issue_id="star-prod-capacity",
                subject="线上服务器",
                aspect_key="equipment_quantity",
                scope="production",
                action="部署扩容",
                business_codes=("HT-STAR-2026-09",),
                value="三台",
                unit="台",
            )
        ]
        # 1. Near-homophone "新桥线上机器扩容" without identity proof -> probable only, context catalog stays empty!
        sel_prob = select_candidates("新桥线上机器扩容怎么排期", targets, project_id="domain-a")
        self.assertEqual(sel_prob.level, "probable")
        ctx_prob = build_context(sel_prob, targets, project_id="domain-a", recipient_id="rec-deepseek")
        self.assertEqual(ctx_prob.serialized, "")
        self.assertEqual(ctx_prob.utf8_bytes, 0)
        self.assertEqual(ctx_prob.rejected_reason, "initiative_not_exact:probable")

        # 2. Add unique contract ID + matching deployment action -> promoted to exact
        sel_exact = select_candidates("合同 HT-STAR-2026-09 线上服务器扩容排期", targets, project_id="domain-a")
        self.assertEqual(sel_exact.level, "exact")
        self.assertEqual(sel_exact.initiative_id, "star")
        ctx_exact = build_context(sel_exact, targets, project_id="domain-a", recipient_id="rec-deepseek")
        self.assertEqual(ctx_exact.included_ids, ("star-prod-cap",))

        # 3. Same contract ID but incompatible maintenance action -> action conflict excluded!
        sel_wrong_action = select_candidates("合同 HT-STAR-2026-09 线上服务器返修维修", targets, project_id="domain-a")
        self.assertEqual(sel_wrong_action.matched, ())
        self.assertEqual(sel_wrong_action.excluded[0].exclude_reason, "action_conflict")

    def test_m08_immediate_turn_inheritance_and_other_client_cutoff(self) -> None:
        targets = [
            LookupTarget(
                target_id="star-prod-cap",
                project_id="domain-a",
                initiative_id="star",
                initiative_name="星桥",
                issue_id="star-prod-capacity",
                subject="服务器",
                aspect_key="equipment_quantity",
                scope="production",
                value="三台",
                unit="台",
            ),
            LookupTarget(
                target_id="whale-prod-cap",
                project_id="domain-a",
                initiative_id="whale",
                initiative_name="蓝鲸",
                issue_id="whale-prod-capacity",
                subject="服务器",
                aspect_key="equipment_quantity",
                scope="production",
                value="五台",
                unit="台",
            ),
        ]
        prior = [TopicTurn(segment_id="s10", text="星桥生产环境服务器上次定了三台。", timestamp_seconds=100.0)]

        # Immediate turn with unique referent inherits exact anchor
        sel_inherit = select_candidates(
            "那台数还是按两台吧",
            targets,
            project_id="domain-a",
            prior_turns=prior,
            current_timestamp_seconds=112.0,
        )
        self.assertEqual(sel_inherit.level, "exact")
        self.assertEqual(sel_inherit.initiative_id, "star")
        self.assertEqual(sel_inherit.matched[0].inherited_from_segment_id, "s10")

        # Distant prior mention (3 minutes earlier) without immediate turn continuity -> probable only (§5.2)
        sel_distant = select_candidates(
            "服务器进度怎么样",
            targets,
            project_id="domain-a",
            prior_turns=prior,
            current_timestamp_seconds=280.0,
        )
        self.assertEqual(sel_distant.level, "probable")

        # Trailing "另一家也一样" cuts off inheritance -> meeting_only
        sel_cutoff = select_candidates(
            "星桥生产三台，另一家也一样",
            targets,
            project_id="domain-a",
            prior_turns=prior,
            current_timestamp_seconds=120.0,
        )
        self.assertEqual(sel_cutoff.level, "meeting_only")
        self.assertIsNone(sel_cutoff.initiative_id)
        self.assertEqual(sel_cutoff.cutoff_reason, "topic_switch_cutoff")

    def test_m09_source_root_lineage_deduplication_preserves_intra_meeting_evolution(self) -> None:
        r_dual_mic = resolve_source_root(recording_session_id="sess-99", meeting_id="m-mic")
        r_dual_sys = resolve_source_root(recording_session_id="sess-99", meeting_id="m-sys")
        r_transcode = resolve_source_root(origin_meeting_id="m-mic", audio_digest="diff-digest", meeting_id="m-mp3")
        r_backflow = resolve_source_root(exported_from_meeting_id="sess-99", meeting_id="m-obsidian-backflow")
        self.assertEqual(r_dual_mic, "sess-99")
        self.assertEqual(r_dual_sys, "sess-99")
        self.assertEqual(r_backflow, "sess-99")
        self.assertEqual(r_transcode, "m-mic")

        # Same recording session contains estimate -> mid-meeting replacement -> qualifier -> two progress items
        f_est = MemoryFact(
            id="m9-est",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-cap",
            modality="proposed",
            scope="production",
            aspect_key="equipment_quantity",
            value="两台",
            numeric_value=2,
            unit="台",
            occurred_at="2026-11-08T10:00:00+08:00",
            source_root=r_dual_mic,
            evidence=(_ev("m9", "s1", "先估两台。", seq=1),),
        )
        f_init_confirm = MemoryFact(
            id="m9-c1",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-cap",
            modality="confirmed",
            scope="production",
            aspect_key="equipment_quantity",
            value="两台",
            numeric_value=2,
            unit="台",
            occurred_at="2026-11-08T10:10:00+08:00",
            effective_from="2026-11-08T10:10:00+08:00",
            source_root=r_dual_mic,
            evidence=(_ev("m9", "s4", "定下两台。", seq=4),),
        )
        f_correction = MemoryFact(
            id="m9-c2",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-cap",
            modality="confirmed",
            scope="production",
            aspect_key="equipment_quantity",
            value="三台",
            numeric_value=3,
            unit="台",
            qualifiers=(Qualifier(role="requirement", text="保留扩容位", evidence_ids=("q1",)),),
            changes=(FactChange(relation="replace", target="m9-c1", aspect_key="equipment_quantity"),),
            occurred_at="2026-11-08T10:35:00+08:00",
            effective_from="2026-11-08T10:35:00+08:00",
            source_root=r_dual_sys,
            evidence=(_ev("m9", "s12", "改为三台，保留扩容位。", seq=12),),
        )
        f_backflow_dup = MemoryFact(
            id="m9-backflow",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-cap",
            modality="confirmed",
            scope="production",
            aspect_key="equipment_quantity",
            value="三台",
            numeric_value=3,
            unit="台",
            occurred_at="2026-11-08T10:35:00+08:00",
            effective_from="2026-11-08T10:35:00+08:00",
            source_root=r_backflow,
            evidence=(_ev("m9-note", "s1", "笔记回流：改为三台。", seq=1),),
        )
        f_unverified_dup = MemoryFact(
            id="m9-unverified",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-cap",
            modality="confirmed",
            scope="production",
            aspect_key="equipment_quantity",
            value="三台",
            numeric_value=3,
            unit="台",
            occurred_at="2026-11-08T10:35:00+08:00",
            effective_from="2026-11-08T10:35:00+08:00",
            source_root=resolve_source_root(lineage_verified=False),
            evidence=(_ev("m9-copy", "s1", "副本：改为三台。", seq=1),),
        )
        self.assertEqual(count_independent_sources([f_correction, f_backflow_dup, f_unverified_dup]), 1)

        res = resolve_issue(
            [f_est, f_init_confirm, f_correction, f_backflow_dup, f_unverified_dup],
            issue_id="star-cap",
            aspect_key="equipment_quantity",
            scope="production",
        )
        self.assertEqual(res.status, "active")
        self.assertEqual(res.current_value, "三台")
        self.assertEqual(res.independent_source_count, 1)
        self.assertEqual([p.id for p in res.proposals], ["m9-est"])
        self.assertEqual([h.id for h in res.historical_facts], ["m9-c1"])
        self.assertIn("保留扩容位", [q.text for q in res.qualifiers])

    def test_m15_m20_m21_corrections_rebinding_and_anti_resurrection(self) -> None:
        # M15: wrong_link 5-second undo + revoked permission blocks undo + homophone client unaffected
        wrong = apply_correction(
            operation_id="op-1",
            action="wrong_link",
            project_id="domain-a",
            target_id="star-prod-cap",
            scope="production",
            current_revision=3,
            feature_key="feat-xinqiao-1",
            meeting_id="m7",
            segment_id="s12",
            now_epoch_s=1000.0,
        )
        self.assertTrue(wrong.applied)
        self.assertIsNotNone(wrong.negative_binding)
        self.assertIsNotNone(wrong.undo_token)

        # Undo within 5s succeeds when source & permission still valid
        undo_ok = apply_correction(
            operation_id="op-1",
            action="undo_wrong_link",
            project_id="domain-a",
            target_id="star-prod-cap",
            current_revision=4,
            now_epoch_s=1003.5,
            undo_token=wrong.undo_token,
            source_still_valid=True,
            permission_still_valid=True,
        )
        self.assertTrue(undo_ok.applied)

        # Undo blocked if permission revoked or > 5s elapsed
        undo_revoked = apply_correction(
            operation_id="op-1",
            action="undo_wrong_link",
            project_id="domain-a",
            target_id="star-prod-cap",
            current_revision=4,
            now_epoch_s=1002.0,
            undo_token=wrong.undo_token,
            source_still_valid=True,
            permission_still_valid=False,
        )
        self.assertFalse(undo_revoked.applied)
        self.assertEqual(undo_revoked.reason, "record_changed_cannot_restore")

        undo_late = apply_correction(
            operation_id="op-1",
            action="undo_wrong_link",
            project_id="domain-a",
            target_id="star-prod-cap",
            current_revision=4,
            now_epoch_s=1006.0,
            undo_token=wrong.undo_token,
        )
        self.assertFalse(undo_late.applied)
        self.assertEqual(undo_late.reason, "undo_window_expired")

        # M20: Safe evidence rebinding across whitespace, minor filler, negation-comma, number change, duplicate
        orig_seg = "星桥生产环境定为三台，保留扩容位。"
        orig_q = "星桥生产环境定为三台，保留扩容位。"
        self.assertTrue(
            rebind_evidence(
                original_segment_text=orig_seg,
                original_quote=orig_q,
                new_segment_text="  星桥生产环境  定为三台，保留扩容位。 ",
            ).rebound
        )
        self.assertTrue(
            rebind_evidence(
                original_segment_text="嗯会义上说，星桥生产环境定为三台，保留扩容位。",
                original_quote="嗯会义上说，星桥生产环境定为三台，保留扩容位。",
                new_segment_text="会议上说，星桥生产环境定为三台，保留扩容位。",
                claim_subject="星桥",
            ).rebound
        )
        # Negation punctuation flip: "不，改三台" -> "不改三台" MUST invalidate!
        neg_punct = rebind_evidence(
            original_segment_text="不，改三台，按期推进。",
            original_quote="不，改三台，按期推进。",
            new_segment_text="不改三台，按期推进。",
        )
        self.assertFalse(neg_punct.rebound)
        self.assertEqual(neg_punct.reason, "punctuation_or_negation_changed")

        # Quantity change: 三台 -> 五台 MUST invalidate!
        num_chg = rebind_evidence(
            original_segment_text=orig_seg,
            original_quote=orig_q,
            new_segment_text="星桥生产环境定为五台，保留扩容位。",
        )
        self.assertFalse(num_chg.rebound)
        self.assertEqual(num_chg.reason, "quantity_changed")

        # Duplicate quote in new segment MUST invalidate!
        dup_chg = rebind_evidence(
            original_segment_text=orig_seg,
            original_quote=orig_q,
            new_segment_text=f"{orig_q} 后面又重复了一遍：{orig_q}",
        )
        self.assertFalse(dup_chg.rebound)
        self.assertEqual(dup_chg.reason, "ambiguous_duplicate_match")

        dep_check = rebind_dependent_claims(
            anchors=[
                {"segment_id": "s1", "quote": orig_q, "original_segment_text": orig_seg},
                {"segment_id": "s2", "quote": "仅限低风险订单。", "original_segment_text": "仅限低风险订单。"},
            ],
            updated_segments={
                "s1": {"text": orig_seg, "revision": 2},
                "s2": {"text": "不限低风险订单。", "revision": 2},
            },
        )
        self.assertFalse(dep_check["valid"])
        self.assertTrue(dep_check["requires_reask"])

        # M21: Delete E5 -> E2 ("两台") MUST NOT resurrect, E6 ("三台已到货") MUST NOT become approval, zero E5 leak!
        timeline = _starbridge_e1_to_e6()
        inv_plan = plan_source_invalidation(timeline, event_kind="delete_meeting", meeting_id="m5")
        self.assertEqual(inv_plan.affected_fact_ids, ("e5-v1",))
        self.assertTrue(inv_plan.tombstones)

        # Simulate physical erasure of E5 from DB (passing timeline WITHOUT e5 + prose-free tombstones)
        without_e5 = [f for f in timeline if f.id != "e5-v1"]
        res_deleted = resolve_issue(
            without_e5,
            issue_id="star-prod-capacity",
            aspect_key="equipment_quantity",
            scope="production",
            tombstones=inv_plan.tombstones,
        )
        self.assertEqual(res_deleted.status, "historical_only")
        self.assertIsNone(res_deleted.current_value)
        self.assertFalse(res_deleted.allow_proactive_use)
        self.assertNotIn("m5", res_deleted.summary_cn)
        self.assertNotIn("三台", res_deleted.summary_cn)

    def test_m25_suspend_and_conditional_resume_state_machine(self) -> None:
        e5 = _starbridge_e1_to_e6()[4]  # confirmed 三台
        f_suspend = MemoryFact(
            id="susp-1",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-prod-capacity",
            modality="confirmed",
            scope="production",
            aspect_key="equipment_quantity",
            value="暂缓采购",
            qualifiers=(Qualifier(role="condition", text="待预算批复后恢复", trigger_key="budget_approval"),),
            changes=(FactChange(relation="suspend", target="e5-v1", aspect_key="equipment_quantity"),),
            occurred_at="2026-12-01T10:00:00+08:00",
            effective_from="2026-12-01T10:00:00+08:00",
            source_root="rec-s1",
            evidence=(_ev("ms1", "s1", "三台采购暂缓，待预算批复后恢复。"),),
        )
        # 1. "可以考虑恢复" (proposal) -> stays suspended
        f_prop_resume = MemoryFact(
            id="prop-res",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-prod-capacity",
            modality="proposed",
            scope="production",
            aspect_key="equipment_quantity",
            value="可以考虑恢复采购",
            proposed_intent="resume",
            occurred_at="2026-12-03T10:00:00+08:00",
            source_root="rec-s2",
            evidence=(_ev("ms2", "s1", "可以考虑恢复采购。"),),
        )
        r_prop = resolve_issue([e5, f_suspend, f_prop_resume], issue_id="star-prod-capacity", aspect_key="equipment_quantity", scope="production")
        self.assertEqual(r_prop.status, "suspended")
        self.assertIsNone(r_prop.current_value)
        assert r_prop.suspended_fact is not None
        self.assertEqual(r_prop.suspended_fact.id, "e5-v1")

        # 2. Resume attempt WITHOUT budget approval condition met -> stays suspended
        f_premature_resume = MemoryFact(
            id="res-unmet",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-prod-capacity",
            modality="confirmed",
            scope="production",
            aspect_key="equipment_quantity",
            value="恢复三台采购",
            changes=(FactChange(relation="resume", target="e5-v1", aspect_key="equipment_quantity"),),
            occurred_at="2026-12-04T10:00:00+08:00",
            effective_from="2026-12-04T10:00:00+08:00",
            source_root="rec-s3",
            evidence=(_ev("ms3", "s1", "先恢复三台采购（预算还没批）。"),),
        )
        r_unmet = resolve_issue([e5, f_suspend, f_premature_resume], issue_id="star-prod-capacity", aspect_key="equipment_quantity", scope="production")
        self.assertEqual(r_unmet.status, "suspended")
        self.assertEqual(r_unmet.rejected_relations[0]["reason"], "unmet_resume_condition")

        # 3. Budget approval met + explicit resume targeting e5-v1 -> active again with pause interval preserved
        f_cond_met = MemoryFact(
            id="cond-met",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-prod-capacity",
            modality="qualified",
            scope="production",
            aspect_key="equipment_quantity",
            value="预算已获批",
            qualifiers=(Qualifier(role="condition_met", text="预算已批复", trigger_key="budget_approval"),),
            occurred_at="2026-12-08T09:00:00+08:00",
            effective_from="2026-12-08T09:00:00+08:00",
            source_root="rec-s4",
            evidence=(_ev("ms4", "s1", "财务预算已正式批复。"),),
        )
        f_valid_resume = MemoryFact(
            id="res-ok",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-prod-capacity",
            modality="confirmed",
            scope="production",
            aspect_key="equipment_quantity",
            value="恢复原三台方案",
            changes=(FactChange(relation="resume", target="e5-v1", aspect_key="equipment_quantity"),),
            occurred_at="2026-12-08T09:05:00+08:00",
            effective_from="2026-12-08T09:05:00+08:00",
            source_root="rec-s4",
            evidence=(_ev("ms4", "s2", "预算已批复，正式恢复原三台采购方案。"),),
        )
        r_resumed = resolve_issue(
            [e5, f_suspend, f_cond_met, f_valid_resume],
            issue_id="star-prod-capacity",
            aspect_key="equipment_quantity",
            scope="production",
        )
        self.assertEqual(r_resumed.status, "active")
        self.assertEqual(r_resumed.current_value, "三台")
        self.assertEqual(len(r_resumed.pause_intervals), 1)

    def test_m26_revoke_voids_without_fallback_and_reapproval_creates_new_version(self) -> None:
        _, e2, _, _, e5, _, _ = _starbridge_e1_to_e6()
        f_revoke = MemoryFact(
            id="rev-e5",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-prod-capacity",
            modality="confirmed",
            scope="production",
            aspect_key="equipment_quantity",
            value="三台方案作废",
            changes=(FactChange(relation="revoke", target="e5-v1", aspect_key="equipment_quantity"),),
            occurred_at="2026-12-01T10:00:00+08:00",
            effective_from="2026-12-01T10:00:00+08:00",
            source_root="rec-rev",
            evidence=(_ev("m-rev", "s1", "三台方案正式作废取消。"),),
        )
        f_new_two = MemoryFact(
            id="new-two-v1",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-prod-capacity",
            modality="confirmed",
            scope="production",
            aspect_key="equipment_quantity",
            value="两台",
            numeric_value=2,
            unit="台",
            occurred_at="2026-12-15T10:00:00+08:00",
            effective_from="2026-12-15T10:00:00+08:00",
            source_root="rec-reapprove",
            evidence=(_ev("m-re", "s3", "今天重新批准按两台采购执行。"),),
        )
        # Between Dec 1 revoke and Dec 15 re-approval: NO active quantity (must NOT fall back to e2!)
        r_gap = resolve_issue(
            [e2, e5, f_revoke, f_new_two],
            issue_id="star-prod-capacity",
            aspect_key="equipment_quantity",
            scope="production",
            effective_at="2026-12-06T12:00:00+08:00",
        )
        self.assertEqual(r_gap.status, "revoked")
        self.assertIsNone(r_gap.current_value)
        self.assertEqual([f.id for f in r_gap.scheduled_future], ["new-two-v1"])

        # After Dec 15: new-two-v1 is active with independent version & effective date (not merged into e2-v1)
        r_after = resolve_issue(
            [e2, e5, f_revoke, f_new_two],
            issue_id="star-prod-capacity",
            aspect_key="equipment_quantity",
            scope="production",
            effective_at="2026-12-20T12:00:00+08:00",
        )
        self.assertEqual(r_after.status, "active")
        self.assertEqual(r_after.current_value, "两台")
        assert r_after.active_fact is not None
        self.assertEqual(r_after.active_fact.id, "new-two-v1")
        self.assertEqual(r_after.effective_from, "2026-12-15T10:00:00+08:00")
        self.assertEqual({h.id for h in r_after.historical_facts}, {"e2-v1", "e5-v1"})

    def test_m27_scoped_temporary_exemption_intersection_and_right_open_expiry(self) -> None:
        general_rule = MemoryFact(
            id="rule-manual",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-audit",
            kind="rule",
            modality="confirmed",
            scope="general",
            aspect_key="review_policy",
            value="全量人工复核",
            occurred_at="2026-11-01T10:00:00+08:00",
            effective_from="2026-11-01",
            source_root="rec-g1",
            evidence=(_ev("mg1", "s1", "所有订单一律执行全量人工复核。"),),
        )
        dec_pilot_exemption = MemoryFact(
            id="rule-pilot-dec",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-audit",
            kind="rule",
            modality="confirmed",
            scope="pilot_customer",
            aspect_key="review_policy",
            value="允许自动审核",
            qualifiers=(
                Qualifier(
                    role="exception",
                    text="12 月仅试点客户允许自动审核",
                    applies_scope="pilot_customer",
                    effective_from="2026-12-01",
                    effective_to="2027-01-01",
                ),
            ),
            occurred_at="2026-11-28T10:00:00+08:00",
            effective_from="2026-12-01",
            effective_to="2027-01-01",
            source_root="rec-g2",
            is_exception=True,
            evidence=(_ev("mg2", "s3", "12 月仅试点客户允许自动审核。"),),
        )
        # 1. Pilot customer in December -> exemption applies
        r_pilot_dec = resolve_issue(
            [general_rule, dec_pilot_exemption],
            issue_id="star-audit",
            aspect_key="review_policy",
            scope="general",
            query_client="pilot_customer",
            effective_at="2026-12-15",
        )
        self.assertEqual(r_pilot_dec.status, "active")
        self.assertEqual(r_pilot_dec.current_value, "允许自动审核")
        self.assertTrue(r_pilot_dec.applied_exception)

        # 2. Other customer in December -> exemption does NOT diffuse
        r_other_dec = resolve_issue(
            [general_rule, dec_pilot_exemption],
            issue_id="star-audit",
            aspect_key="review_policy",
            scope="general",
            query_client="regular_customer",
            effective_at="2026-12-15",
        )
        self.assertEqual(r_other_dec.status, "active")
        self.assertEqual(r_other_dec.current_value, "全量人工复核")
        self.assertFalse(r_other_dec.applied_exception)

        # 3. Pilot customer on Jan 1 (right-open [2026-12-01, 2027-01-01)) -> falls back to general rule!
        r_pilot_jan = resolve_issue(
            [general_rule, dec_pilot_exemption],
            issue_id="star-audit",
            aspect_key="review_policy",
            scope="general",
            query_client="pilot_customer",
            effective_at="2027-01-01",
        )
        self.assertEqual(r_pilot_jan.status, "active")
        self.assertEqual(r_pilot_jan.current_value, "全量人工复核")
        self.assertFalse(r_pilot_jan.applied_exception)

    def test_m28_concurrent_branch_order_invariance_cycle_rejection_and_aspect_isolation(self) -> None:
        base = MemoryFact(
            id="b0",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-cap",
            modality="confirmed",
            scope="production",
            aspect_key="equipment_quantity",
            value="两台",
            numeric_value=2,
            unit="台",
            occurred_at="2026-11-01T10:00:00+08:00",
            effective_from="2026-11-01T10:00:00+08:00",
            source_root="r0",
        )
        # Two concurrent changes targeting b0 + injected cycle b1 <-> b2
        branch_a = MemoryFact(
            id="b1",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-cap",
            modality="confirmed",
            scope="production",
            aspect_key="equipment_quantity",
            value="三台",
            numeric_value=3,
            unit="台",
            changes=(
                FactChange(relation="replace", target="b0", aspect_key="equipment_quantity"),
                FactChange(relation="replace", target="b2", aspect_key="equipment_quantity"),
            ),
            occurred_at="2026-11-10T10:00:00+08:00",
            effective_from="2026-11-10T10:00:00+08:00",
            source_root="r1",
        )
        branch_b = MemoryFact(
            id="b2",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-cap",
            modality="confirmed",
            scope="production",
            aspect_key="equipment_quantity",
            value="四台",
            numeric_value=4,
            unit="台",
            changes=(
                FactChange(relation="replace", target="b0", aspect_key="equipment_quantity"),
                FactChange(relation="replace", target="b1", aspect_key="equipment_quantity"),
            ),
            occurred_at="2026-11-10T10:00:00+08:00",
            effective_from="2026-11-10T10:00:00+08:00",
            source_root="r2",
        )
        # Wait: with cycle b1->b2 and b2->b1, ensure swapping arrival order never picks arrival-order winner!
        # Without direct cycle between b1 and b2 (pure concurrent branches targeting b0):
        pure_a = MemoryFact(**{**branch_a.__dict__, "changes": (FactChange(relation="replace", target="b0", aspect_key="equipment_quantity"),)})
        pure_b = MemoryFact(**{**branch_b.__dict__, "changes": (FactChange(relation="replace", target="b0", aspect_key="equipment_quantity"),)})
        other_aspect = MemoryFact(
            id="exp-1",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-cap",
            modality="confirmed",
            scope="production",
            aspect_key="expansion_capacity",
            value="预留双机柜扩容位",
            occurred_at="2026-11-02T10:00:00+08:00",
            effective_from="2026-11-02T10:00:00+08:00",
            source_root="r0",
        )
        results = [
            resolve_issue(perm, issue_id="star-cap", aspect_key="equipment_quantity", scope="production")
            for perm in itertools.permutations([base, pure_a, pure_b, other_aspect])
        ]
        for r in results:
            self.assertEqual(r.status, "disputed")
            self.assertIsNone(r.current_value)
            self.assertEqual(tuple(f.id for f in r.conflicting_facts), ("b1", "b2"))

        # Cycle rejection test (`b1 -> b2` and `b2 -> b1` plus self-loop)
        self_loop = MemoryFact(
            id="loop-1",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-loop",
            modality="confirmed",
            scope="production",
            aspect_key="equipment_quantity",
            value="两台",
            numeric_value=2,
            unit="台",
            changes=(FactChange(relation="replace", target="loop-1", aspect_key="equipment_quantity"),),
            occurred_at="2026-11-01T10:00:00+08:00",
            effective_from="2026-11-01T10:00:00+08:00",
            source_root="r0",
        )
        # Cycle rejection test (`b1 -> b2` and `b2 -> b1`, 3-cycle, plus self-loop):
        # ALL cycle edges MUST be rejected and mutual cycle MUST return `status='disputed'`, `current_value=None`!
        for perm in ([branch_a, branch_b], [branch_b, branch_a], [base, branch_a, branch_b], [base, branch_b, branch_a]):
            r_cycle = resolve_issue(perm, issue_id="star-cap", aspect_key="equipment_quantity", scope="production")
            self.assertEqual(r_cycle.status, "disputed")
            self.assertIsNone(r_cycle.current_value)
            self.assertEqual(tuple(f.id for f in r_cycle.conflicting_facts), ("b1", "b2"))
            cycle_rejects = {(item["actor_id"], item["target_id"]) for item in r_cycle.rejected_relations if item["reason"] == "cycle_detected"}
            self.assertEqual(cycle_rejects, {("b1", "b2"), ("b2", "b1")})

        r_self = resolve_issue([self_loop], issue_id="star-loop", aspect_key="equipment_quantity", scope="production")
        self.assertTrue(any(item["reason"] == "cycle_detected" for item in r_self.rejected_relations))

        # Unrelated aspect on the same issue remains completely usable!
        r_other = resolve_issue([base, pure_a, pure_b, other_aspect], issue_id="star-cap", aspect_key="expansion_capacity", scope="production")
        self.assertEqual(r_other.status, "active")
        self.assertEqual(r_other.current_value, "预留双机柜扩容位")

    def test_m29_risk_without_reconsideration_clause_and_distinct_progress_stages(self) -> None:
        # 1. Risk WITHOUT reconsideration clause does NOT auto-suspend or pause active decision
        plain_decision = MemoryFact(
            id="d-plain",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-cap",
            modality="confirmed",
            scope="production",
            aspect_key="equipment_quantity",
            value="两台",
            numeric_value=2,
            unit="台",
            occurred_at="2026-11-08T10:00:00+08:00",
            effective_from="2026-11-08T10:00:00+08:00",
            source_root="r1",
        )
        risk_only = MemoryFact(
            id="d-risk",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-cap",
            modality="qualified",
            scope="production",
            aspect_key="equipment_quantity",
            value="昨晚压测出现抖动",
            qualifiers=(Qualifier(role="risk", text="昨晚压测出现抖动"),),
            occurred_at="2026-11-09T10:00:00+08:00",
            effective_from="2026-11-09T10:00:00+08:00",
            source_root="r2",
        )
        r_risk = resolve_issue([plain_decision, risk_only], issue_id="star-cap", aspect_key="equipment_quantity", scope="production")
        self.assertEqual(r_risk.status, "active")
        self.assertEqual(r_risk.current_value, "两台")
        self.assertEqual(r_risk.active_risks, ("昨晚压测出现抖动",))

        # 2. Mandatory execution prerequisite ("须压测通过方可上线") stays conditional until satisfied
        prereq_decision = MemoryFact(
            id="d-prereq",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-launch",
            modality="confirmed",
            scope="production",
            aspect_key="delivery_schedule",
            value="周五上线",
            qualifiers=(Qualifier(role="prerequisite", text="须压测通过方可上线", trigger_key="load_test_pass"),),
            occurred_at="2026-11-10T10:00:00+08:00",
            effective_from="2026-11-10T10:00:00+08:00",
            source_root="r3",
        )
        p_ordered = MemoryFact(
            id="p-ord",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-launch",
            kind="work_item",
            modality="progress",
            scope="production",
            aspect_key="delivery_schedule",
            value="已下单",
            occurred_at="2026-11-11T09:00:00+08:00",
            source_root="r4",
            work_item=WorkItemFields(deliverable="服务器", stage="ordered"),
        )
        p_arrived = MemoryFact(
            id="p-arr",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-launch",
            kind="work_item",
            modality="progress",
            scope="production",
            aspect_key="delivery_schedule",
            value="已到货",
            occurred_at="2026-11-12T09:00:00+08:00",
            source_root="r5",
            work_item=WorkItemFields(deliverable="服务器", stage="arrived"),
        )
        p_deployed = MemoryFact(
            id="p-dep",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-launch",
            kind="work_item",
            modality="progress",
            scope="production",
            aspect_key="delivery_schedule",
            value="已部署",
            occurred_at="2026-11-13T09:00:00+08:00",
            source_root="r6",
            work_item=WorkItemFields(deliverable="服务器", stage="deployed"),
        )
        r_unmet = resolve_issue(
            [prereq_decision, p_ordered, p_arrived, p_deployed],
            issue_id="star-launch",
            aspect_key="delivery_schedule",
            scope="production",
        )
        self.assertEqual(r_unmet.status, "conditional")
        self.assertEqual(r_unmet.unmet_prerequisites, ("须压测通过方可上线",))
        self.assertEqual([p.stage for p in r_unmet.progress_items], ["ordered", "arrived", "deployed"])

    def test_m38_f2_v10_v11_unified_ask_selection_manual_protection_and_retirement_patch(self) -> None:
        self.assertTrue(is_evolution_enabled({}))
        self.assertFalse(is_evolution_enabled({"VERA_MEMORY_EVOLUTION_V2": "0"}))

        v10_auto = {
            "id": "v10-star-2",
            "kind": "rule",
            "subject": "星桥",
            "key": "服务器数量",
            "scope": "生产环境",
            "text": "生产环境定为两台",
            "aliases": [],
            "effective_on": "2026-11-08",
            "superseded_on": None,
            "superseded_by": None,
            "status": "active",
            "origin": "learned",
            "pinned": False,
            "groups": [{"meeting_id": "m2", "quotes": [{"meeting_id": "m2", "segment_id": "s9", "revision": 1, "event_seq": 9}]}],
        }
        patch_replace = compute_v10_retirement_patch(
            v10_auto,
            relation="replace",
            effective_date="2026-11-25T14:30:00+08:00",
            successor_id="e5-v1",
        )
        self.assertIn(patch_replace["status"], V10_ALLOWED_STORED_STATUSES)
        self.assertEqual(patch_replace, {"status": "active", "superseded_on": "2026-11-25", "superseded_by": "e5-v1"})

        patch_revoke = compute_v10_retirement_patch(
            v10_auto,
            relation="revoke",
            effective_date="2026-12-01",
            successor_id="rev-1",
        )
        self.assertIn(patch_revoke["status"], V10_ALLOWED_STORED_STATUSES)
        self.assertEqual(patch_revoke["status"], "disabled")

        # Manual/corrected v10 card must NOT be silently overwritten by same-meeting/older auto v11
        v10_manual = {
            "id": "v10-manual-cedar",
            "kind": "rule",
            "subject": "青杉",
            "key": "验收规则",
            "scope": "production",
            "text": "人工精调：青杉样机须连续 72 小时稳态通过验收",
            "aliases": [],
            "effective_on": "2026-11-20",
            "superseded_on": None,
            "superseded_by": None,
            "status": "active",
            "origin": "corrected",
            "pinned": True,
            "asserted_at": 1800000000.0,
            "groups": [{"meeting_id": "m-cedar", "quotes": [{"meeting_id": "m-cedar", "segment_id": "s2", "revision": 1, "event_seq": 2}]}],
        }
        v11_auto_override_attempt = MemoryFact(
            id="v11-auto-cedar",
            project_id="domain-a",
            initiative_id="青杉",
            issue_id="青杉-acceptance_rule",
            kind="rule",
            modality="confirmed",
            scope="production",
            aspect_key="acceptance_rule",
            value="自动提取试图覆盖为 24 小时",
            changes=(FactChange(relation="replace", target="v10-manual-cedar", aspect_key="acceptance_rule"),),
            occurred_at="2026-11-20T10:00:00+08:00",
            effective_from="2026-11-20T10:00:00+08:00",
            source_root="m-cedar",
            subject="青杉",
            origin="learned",
            evidence=(_ev("m-cedar", "s2", "24 小时"),),
        )
        v11_star_replace = _starbridge_e1_to_e6()[4]  # e5-v1 replaces e2-v1; link it to v10-star-2
        v11_star_linked = MemoryFact(
            **{
                **v11_star_replace.__dict__,
                "changes": (FactChange(relation="replace", target="v10-star-2", aspect_key="equipment_quantity"),),
            }
        )
        cards = select_resolved_ask_cards(
            [v10_auto, v10_manual],
            [v11_star_linked, v11_auto_override_attempt],
            project_id="domain-a",
            effective_at="2026-12-01",
            max_cards=3,
        )
        # Unified settlement: v10-star-2 + v11_star_linked collapse into ONE card (e5-v1), and v10-manual-cedar stays protected!
        self.assertEqual(len(cards), 2)
        card_ids = {c["id"] for c in cards}
        self.assertIn("e5-v1", card_ids)
        self.assertNotIn("v10-star-2", card_ids)
        self.assertIn("v10-manual-cedar", card_ids)

        # quality_only learned v10 card must NOT be adapted as precursor
        self.assertIsNone(adapt_v10_entry({**v10_auto, "quality_only": True}, project_id="domain-a"))

        # Legacy manual v10 card WITHOUT asserted_at/updated_at/created_at or groups MUST NOT be overwritten by older/undated auto v11!
        v10_manual_no_ts = {
            "id": "v10-man-1",
            "kind": "rule",
            "subject": "青杉",
            "key": "验收规则",
            "scope": "production",
            "text": "人工规则：72小时",
            "aliases": [],
            "effective_on": "2026-11-20",
            "status": "active",
            "origin": "manual",
            "groups": [],
        }
        v11_earlier_auto = MemoryFact(
            id="v11-early",
            project_id="domain-a",
            initiative_id="青杉",
            issue_id="青杉-acceptance_rule",
            kind="rule",
            modality="confirmed",
            scope="production",
            aspect_key="acceptance_rule",
            value="自动旧规则：24小时",
            changes=(FactChange(relation="replace", target="v10-man-1", aspect_key="acceptance_rule"),),
            occurred_at="2026-11-05T10:00:00+08:00",
            effective_from="2026-11-05",
            source_root="rec-old",
            subject="青杉",
            origin="learned",
        )
        cards_no_ts = select_resolved_ask_cards(
            [v10_manual_no_ts],
            [v11_earlier_auto],
            project_id="domain-a",
            effective_at="2026-12-01",
            max_cards=3,
        )
        self.assertEqual([(c["id"], c["origin"], c["value"]) for c in cards_no_ts], [("v10-man-1", "manual", "人工规则：72小时")])

        # Even if both manual card and auto card completely lack timestamps (`asserted_at == 0`, `effective_from=None`), default fail-closed protects manual!
        v10_manual_completely_undated = {**v10_manual_no_ts, "id": "v10-man-undated", "effective_on": None}
        v11_undated_auto = MemoryFact(
            **{
                **v11_earlier_auto.__dict__,
                "id": "v11-undated",
                "occurred_at": None,
                "effective_from": None,
                "changes": (FactChange(relation="replace", target="v10-man-undated", aspect_key="acceptance_rule"),),
            }
        )
        cards_undated = select_resolved_ask_cards(
            [v10_manual_completely_undated],
            [v11_undated_auto],
            project_id="domain-a",
            max_cards=3,
        )
        self.assertEqual([(c["id"], c["origin"]) for c in cards_undated], [("v10-man-undated", "manual")])

    def test_m40_and_m41_single_project_context_and_strict_2kib_utf8_budget(self) -> None:
        targets = [
            LookupTarget(
                target_id=f"star-item-{i}",
                project_id="domain-a",
                initiative_id="star",
                initiative_name="星桥",
                issue_id=f"star-issue-{i}",
                subject=f"星桥核心子系统模块{i:02d}",
                aspect_key="review_policy",
                scope="production",
                value="自动审核放行但须保留完整双人复核审计日志",
                qualifiers=(
                    Qualifier(
                        role="exception",
                        text=f"例外限制条款第{i:02d}项：单笔超过五十万元或涉及跨境结算的订单一律转人工三级审批严禁自动放行",
                    ),
                ),
            )
            for i in range(1, 25)
        ] + [
            LookupTarget(
                target_id="whale-item-1",
                project_id="domain-a",
                initiative_id="whale",
                initiative_name="蓝鲸",
                issue_id="whale-issue-1",
                subject="蓝鲸网关",
                aspect_key="review_policy",
                scope="production",
                value="人工审核",
            )
        ]

        # M40a: Generic title "周会" -> empty catalog
        sel_generic = select_candidates("周会", targets, project_id="domain-a")
        ctx_generic = build_context(sel_generic, targets, project_id="domain-a", recipient_id="rec-1")
        self.assertEqual(ctx_generic.serialized, "")

        # M40b: Mixed projects in one segment -> empty catalog (never leak Starbridge into Blue Whale!)
        sel_mixed = select_candidates("今天周会一起过一下星桥和蓝鲸的审核规则", targets, project_id="domain-a")
        self.assertEqual(sel_mixed.level, "meeting_only")
        self.assertEqual(sel_mixed.mixed_initiatives, ("star", "whale"))
        ctx_mixed = build_context(sel_mixed, targets, project_id="domain-a", recipient_id="rec-1")
        self.assertEqual(ctx_mixed.serialized, "")
        self.assertEqual(ctx_mixed.rejected_reason, "mixed_initiatives")

        # M41a: Single exact initiative ("星桥") with 24 sibling modules -> initiative_level is 'exact', per-issue level is 'probable'
        sel_star = select_candidates("星桥生产环境订单审核规则复盘", targets, project_id="domain-a")
        self.assertEqual(sel_star.initiative_level, "exact")
        self.assertEqual(sel_star.level, "probable")
        ctx_unknown = build_context(
            sel_star, targets, project_id="domain-a", recipient_id="rec-1", remaining_context_bytes=None
        )
        self.assertEqual(ctx_unknown.serialized, "")
        self.assertEqual(ctx_unknown.rejected_reason, "unknown_remaining_context")

        ctx_no_split = build_context(
            sel_star, targets, project_id="domain-a", recipient_id="rec-1", would_force_chapter_split=True
        )
        self.assertEqual(ctx_no_split.serialized, "")
        self.assertEqual(ctx_no_split.rejected_reason, "would_force_chapter_split")

        # M41b: 24 long Chinese candidates > 2 KiB -> strict UTF-8 <= 2048 bytes, zero truncated qualifiers, zero internal IDs!
        ctx_2k = build_context(sel_star, targets, project_id="domain-a", recipient_id="rec-1", max_bytes=DEFAULT_CONTEXT_MAX_BYTES)
        self.assertGreater(len(ctx_2k.included_ids), 0)
        self.assertLess(len(ctx_2k.included_ids), 20)
        self.assertLessEqual(ctx_2k.utf8_bytes, DEFAULT_CONTEXT_MAX_BYTES)
        self.assertEqual(ctx_2k.utf8_bytes, len(ctx_2k.serialized.encode("utf-8")))
        self.assertNotIn("star-issue-", ctx_2k.serialized)
        self.assertNotIn("whale", ctx_2k.serialized)
        parsed_wire = json.loads(ctx_2k.serialized)
        for item in parsed_wire["catalog"]:
            self.assertRegex(item["ref"], r"^c\d+$")
            # Every included item retains its full untruncated exception text!
            self.assertTrue(item["qualifiers"][0]["text"].endswith("一律转人工三级审批严禁自动放行"))

    def test_m42_f3_aspect_normalization_and_two_layer_entry_relation_isolation(self) -> None:
        self.assertEqual(
            normalize_aspect_key("server_count", existing_keys=["equipment_quantity"], unit="台"),
            "equipment_quantity",
        )
        self.assertEqual(
            normalize_aspect_key("数量", existing_keys=["equipment_quantity"], unit="台"),
            "equipment_quantity",
        )

        cmap = {
            "c1": ContextTargetBinding(
                local_ref="c1",
                project_id="domain-a",
                initiative_id="star",
                issue_id="star-prod-capacity",
                target_version_id="e2-v1",
                target_pipeline=11,
                subject="星桥生产服务器",
                aspect_key="equipment_quantity",
                scope="production",
                value="两台",
                numeric_value=2,
                unit="台",
                grant_epoch=5,
            ),
            "c2": ContextTargetBinding(
                local_ref="c2",
                project_id="domain-a",
                initiative_id="star",
                issue_id="star-review",
                target_version_id="rev-v1",
                target_pipeline=11,
                subject="星桥订单审核",
                aspect_key="review_policy",
                scope="production",
                value="全量人工复核",
                grant_epoch=5,
            ),
        }
        segments = {
            1: "因为压测没过，星桥生产服务器最终定为三台，保留扩容位。",
            2: "今天只同步了一下排期进度，没有讨论具体数字。",
            3: "星桥订单可自动审核，但仅限五万元以下低风险订单。",
        }
        raw_payload = {
            "entries": [
                # Entry 0: Valid fact with drifting aspect_key 'server_count' + ONE unknown local ref 'c99' + ONE wrong-aspect target 'c2'
                # -> Relation-level isolation strips bad relations, keeps valid grounded fact normalized to 'equipment_quantity'!
                {
                    "kind": "decision",
                    "modality": "confirmed",
                    "subject": "星桥生产服务器",
                    "scope": "生产环境",
                    "aspect_key": "server_count",
                    "value": "三台",
                    "numeric_value": 3,
                    "unit": "台",
                    "qualifiers": [{"role": "requirement", "text": "保留扩容位", "evidence_ids": [1]}],
                    "changes": [
                        {"relation": "replace", "target": "c99", "aspect_key": "server_count"},
                        {"relation": "replace", "target": "c2", "aspect_key": "server_count"},
                    ],
                    "evidence_ids": [1],
                },
                # Entry 1: Hallucinated historical catalog value ("两台") cited against segment 2 (no "两台" in segment 2!) -> Entry rejected!
                {
                    "kind": "decision",
                    "modality": "confirmed",
                    "subject": "星桥生产服务器",
                    "scope": "production",
                    "aspect_key": "equipment_quantity",
                    "value": "两台",
                    "numeric_value": 2,
                    "unit": "台",
                    "evidence_ids": [2],
                },
                # Entry 2: Corrupted qualifier (fabricated 999万 not in segment 3) on affirmative decision -> Whole entry rejected!
                {
                    "kind": "rule",
                    "modality": "confirmed",
                    "subject": "星桥订单审核",
                    "scope": "production",
                    "aspect_key": "review_policy",
                    "value": "可自动审核",
                    "qualifiers": [{"role": "condition", "text": "仅限 999 万元以下订单", "evidence_ids": [3]}],
                    "evidence_ids": [3],
                },
                # Entry 3: Dropped strict qualifier from segment 3 -> Whole entry rejected!
                {
                    "kind": "rule",
                    "modality": "confirmed",
                    "subject": "星桥订单审核",
                    "scope": "",
                    "aspect_key": "review_policy",
                    "value": "可自动审核",
                    "qualifiers": [],
                    "evidence_ids": [3],
                },
                # Entry 4: Forbidden legacy free-form `fields` dict -> Entry rejected!
                {
                    "kind": "decision",
                    "modality": "confirmed",
                    "subject": "星桥生产服务器",
                    "aspect_key": "equipment_quantity",
                    "value": "三台",
                    "fields": {"server_count": 3},
                    "evidence_ids": [1],
                },
            ]
        }

        outcomes = parse_v11_candidates(
            raw_payload,
            segments,
            project_id="domain-a",
            meeting_id="m-42",
            source_root="rec-42",
            context_map=cmap,
            initiative_id="star",
            current_grant_epoch=5,
        )
        self.assertEqual(len(outcomes), 5)

        # Entry 0 kept via relation-level isolation!
        self.assertEqual(outcomes[0].status, "accepted")
        assert outcomes[0].fact is not None
        self.assertEqual(outcomes[0].fact.aspect_key, "equipment_quantity")
        self.assertEqual(outcomes[0].fact.scope, "production")
        self.assertEqual(outcomes[0].fact.changes, ())
        self.assertEqual(
            [s.reason for s in outcomes[0].stripped_changes],
            ["unknown_local_target", "incompatible_target_aspect"],
        )

        # Entries 1..4 all isolated and rejected without harming Entry 0!
        self.assertEqual(outcomes[1].status, "rejected")
        self.assertEqual(outcomes[1].reject_code, "catalog_value_as_quote")
        self.assertEqual(outcomes[2].status, "rejected")
        self.assertEqual(outcomes[2].reject_code, "corrupted_qualifiers")
        self.assertEqual(outcomes[3].status, "rejected")
        self.assertEqual(outcomes[3].reject_code, "dropped_strict_qualifier")
        self.assertEqual(outcomes[4].status, "rejected")
        self.assertEqual(outcomes[4].reject_code, "free_fields_dict_forbidden")

    def test_m43_homophone_clients_polyphones_and_same_equipment_model(self) -> None:
        # Verify polyphone support (e.g., 重行 -> zhongxing / zhonghang / chongxing / chonghang)
        poly_variants = toneless_pinyin_variants("重行")
        self.assertIn("chonghang", poly_variants)
        self.assertIn("zhongxing", poly_variants)

        targets = [
            LookupTarget(
                target_id="star-1",
                project_id="domain-a",
                initiative_id="xingqiao_star",
                initiative_name="星桥",
                issue_id="star-sr200",
                subject="SR-200 服务器",
                aspect_key="equipment_quantity",
                scope="production",
                business_codes=("HT-XQ-STAR-01",),
                equipment_models=("SR-200",),
                value="三台",
            ),
            LookupTarget(
                target_id="prosper-1",
                project_id="domain-a",
                initiative_id="xingqiao_prosper",
                initiative_name="兴桥",
                issue_id="prosper-sr200",
                subject="SR-200 服务器",
                aspect_key="equipment_quantity",
                scope="production",
                business_codes=("HT-XQ-PROS-02",),
                equipment_models=("SR-200",),
                value="六台",
            ),
            LookupTarget(
                target_id="chonghang-1",
                project_id="domain-a",
                initiative_id="chonghang",
                initiative_name="重行",
                issue_id="chonghang-sr200",
                subject="SR-200 服务器",
                aspect_key="equipment_quantity",
                scope="production",
                business_codes=("HT-CH-03",),
                equipment_models=("SR-200",),
                value="八台",
            ),
        ]

        # 1. Pure phonetic / homophone ASR ("新桥 SR-200 生产服务器") -> probable tie, never sent, never renames!
        sel_homophone = select_candidates("新桥 SR-200 生产服务器数量", targets, project_id="domain-a")
        self.assertEqual(sel_homophone.level, "probable")
        self.assertIsNone(sel_homophone.initiative_id)
        ctx_homophone = build_context(sel_homophone, targets, project_id="domain-a", recipient_id="rec-1")
        self.assertEqual(ctx_homophone.serialized, "")

        # 2. Exact script + contract for 兴桥 -> hits ONLY 兴桥, preserving original script "兴桥"!
        sel_prosper = select_candidates("兴桥合同 HT-XQ-PROS-02 的 SR-200 生产服务器数量", targets, project_id="domain-a")
        self.assertEqual(sel_prosper.level, "exact")
        self.assertEqual(sel_prosper.initiative_id, "xingqiao_prosper")
        self.assertEqual([h.target.target_id for h in sel_prosper.matched], ["prosper-1"])
        self.assertEqual(sel_prosper.matched[0].target.initiative_name, "兴桥")

    def test_m44_untrusted_import_date_relative_deadline_and_date_confirmation_replay(self) -> None:
        # Imported old recording with file-copy date (`time_trusted=False`) saying "下周完成部署" and hallucinated due_at
        outcomes = parse_v11_candidates(
            {
                "entries": [
                    {
                        "kind": "work_item",
                        "modality": "progress",
                        "subject": "星桥生产服务器",
                        "scope": "production",
                        "aspect_key": "deployment_progress",
                        "value": "下周完成部署",
                        "effective_from": "2026-12-31",
                        "work_item": {
                            "deliverable": "星桥生产服务器",
                            "assignee": "交付组",
                            "due_at": "2027-01-07",
                            "stage": "scheduled",
                        },
                        "evidence_ids": [1],
                    }
                ]
            },
            {1: "星桥生产服务器下周安排部署。"},
            project_id="domain-a",
            meeting_id="m-import-old",
            source_root="rec-import-old",
            initiative_id="star",
            occurred_at="2026-12-30T10:00:00+08:00",
            known_at="2026-12-30T10:05:00+08:00",
            time_source="file_mtime",
            time_trusted=False,
            single_track_or_import=True,
        )
        self.assertEqual(outcomes[0].status, "accepted")
        untrusted_fact = outcomes[0].fact
        assert untrusted_fact is not None
        self.assertFalse(untrusted_fact.time_trusted)
        self.assertIsNone(untrusted_fact.occurred_at)
        self.assertIsNone(untrusted_fact.effective_from)
        assert untrusted_fact.work_item is not None
        self.assertIsNone(untrusted_fact.work_item.due_at)

    def test_m45_three_temporal_axes_occurred_effective_and_known_plus_day_precision(self) -> None:
        e2 = _starbridge_e1_to_e6()[1]  # Nov 8 confirmed 两台, known Nov 8
        # Nov 25 decision effective Dec 1, backfilled into Vera on Dec 3 (`known_at = 2026-12-03`)
        e5_future_switch = MemoryFact(
            id="e5-dec1",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-prod-capacity",
            modality="confirmed",
            scope="production",
            aspect_key="equipment_quantity",
            value="三台",
            numeric_value=3,
            unit="台",
            changes=(FactChange(relation="replace", target="e2-v1", aspect_key="equipment_quantity"),),
            occurred_at="2026-11-25T14:30:00+08:00",
            effective_from="2026-12-01",
            known_at="2026-12-03T09:00:00+08:00",
            source_root="rec-e5",
            subject="星桥生产环境服务器",
        )

        # 1. Ask today (Dec 10) "what applied on Nov 28?" -> 2 units active + future Dec 1 switch to 3 units noted!
        r_nov28_today = resolve_issue(
            [e2, e5_future_switch],
            issue_id="star-prod-capacity",
            aspect_key="equipment_quantity",
            scope="production",
            effective_at="2026-11-28",
            known_at="2026-12-10T10:00:00+08:00",
        )
        self.assertEqual(r_nov28_today.status, "active")
        self.assertEqual(r_nov28_today.current_value, "两台")
        self.assertEqual([f.value for f in r_nov28_today.scheduled_future], ["三台"])

        # 2. Ask today (Dec 10) "what applied on Dec 2?" -> 3 units (marked as backfilled because known Dec 3 > effective Dec 1)
        r_dec2_today = resolve_issue(
            [e2, e5_future_switch],
            issue_id="star-prod-capacity",
            aspect_key="equipment_quantity",
            scope="production",
            effective_at="2026-12-02",
            known_at="2026-12-10T10:00:00+08:00",
        )
        self.assertEqual(r_dec2_today.status, "active")
        self.assertEqual(r_dec2_today.current_value, "三台")
        self.assertTrue(r_dec2_today.is_backfilled)

        # 3. Simulate Vera on Dec 2 (`known_at="2026-12-02"`) -> backfill NOT yet known, returns 2 units!
        r_dec2_sim = resolve_issue(
            [e2, e5_future_switch],
            issue_id="star-prod-capacity",
            aspect_key="equipment_quantity",
            scope="production",
            effective_at="2026-12-02",
            known_at="2026-12-02",
            purpose="replay",
        )
        self.assertEqual(r_dec2_sim.status, "active")
        self.assertEqual(r_dec2_sim.current_value, "两台")
        self.assertEqual(r_dec2_sim.scheduled_future, ())

        # 4. Same-day date-only precision without replacement edge -> MUST NOT arbitrarily rank, returns disputed!
        day_a = MemoryFact(
            id="day-a",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-day",
            modality="confirmed",
            scope="production",
            aspect_key="equipment_quantity",
            value="两台",
            numeric_value=2,
            unit="台",
            occurred_at="2026-11-25",
            effective_from="2026-11-25",
            time_precision="day",
            source_root="ra",
        )
        day_b = MemoryFact(
            id="day-b",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-day",
            modality="confirmed",
            scope="production",
            aspect_key="equipment_quantity",
            value="三台",
            numeric_value=3,
            unit="台",
            occurred_at="2026-11-25",
            effective_from="2026-11-25",
            time_precision="day",
            source_root="rb",
        )
        r_same_day = resolve_issue([day_a, day_b], issue_id="star-day", aspect_key="equipment_quantity", scope="production")
        self.assertEqual(r_same_day.status, "disputed")

    def test_m55_f5_untrusted_time_old_recording_never_overrides_or_freezes_active_decision(self) -> None:
        # Nov 25 trusted active decision: 3 units
        e5_trusted = MemoryFact(
            id="e5-v1",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-prod-capacity",
            modality="confirmed",
            scope="production",
            aspect_key="equipment_quantity",
            value="三台",
            numeric_value=3,
            unit="台",
            qualifiers=(Qualifier(role="requirement", text="保留扩容位"),),
            pending_precursor=PrecursorHint(value="两台", numeric_value=2, unit="台", scope="production"),
            occurred_at="2026-11-25T14:30:00+08:00",
            effective_from="2026-11-25T14:30:00+08:00",
            known_at="2026-11-25T15:10:00+08:00",
            time_trusted=True,
            source_root="rec-e5",
            evidence=(_ev("m5", "s18", "生产环境从两台改为三台，保留扩容位。"),),
        )
        # Dec 30 imported old recording with unknown original meeting date (`time_trusted=False`) saying "两台"
        imported_untrusted = MemoryFact(
            id="imp-old-v1",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-prod-capacity",
            modality="confirmed",
            scope="production",
            aspect_key="equipment_quantity",
            value="两台",
            numeric_value=2,
            unit="台",
            occurred_at=None,
            effective_from=None,
            known_at="2026-12-30T10:00:00+08:00",
            time_source="import_today_fallback",
            time_precision="unknown",
            time_trusted=False,
            has_explicit_effective_window=False,
            source_root="rec-imp-old",
            evidence=(_ev("m-imp", "s2", "生产环境定为两台。"),),
        )

        # 1. Before original date is confirmed:
        # MUST NOT overwrite 3 units, and MUST NOT trigger `disputed` freeze on in-meeting reminders!
        r_before_confirm = resolve_issue(
            [e5_trusted, imported_untrusted],
            issue_id="star-prod-capacity",
            aspect_key="equipment_quantity",
            scope="production",
            purpose="reminder",
        )
        self.assertEqual(r_before_confirm.status, "active")
        self.assertEqual(r_before_confirm.current_value, "三台")
        self.assertTrue(r_before_confirm.allow_proactive_use)
        self.assertEqual([f.id for f in r_before_confirm.untrusted_historical_facts], ["imp-old-v1"])
        self.assertEqual(r_before_confirm.conflicting_facts, ())

        # 2. Owner confirms original recording date was Nov 8 (`2026-11-08`) -> settles as historical precursor!
        confirmed_nov8 = MemoryFact(
            **{
                **imported_untrusted.__dict__,
                "id": "imp-old-v2-nov8",
                "occurred_at": "2026-11-08T14:00:00+08:00",
                "effective_from": "2026-11-08T14:00:00+08:00",
                "known_at": "2026-12-30T10:30:00+08:00",
                "time_source": "owner_confirmed",
                "time_precision": "second",
                "time_trusted": True,
            }
        )
        r_nov8 = resolve_issue(
            [e5_trusted, confirmed_nov8],
            issue_id="star-prod-capacity",
            aspect_key="equipment_quantity",
            scope="production",
        )
        self.assertEqual(r_nov8.status, "active")
        self.assertEqual(r_nov8.current_value, "三台")
        self.assertEqual([h.id for h in r_nov8.historical_facts], ["imp-old-v2-nov8"])
        self.assertEqual(r_nov8.untrusted_historical_facts, ())

        # 3. Owner confirms original recording date was Dec 10 (`2026-12-10`) WITH explicit replacement basis -> updates active chain!
        confirmed_dec10_replace = MemoryFact(
            **{
                **imported_untrusted.__dict__,
                "id": "imp-old-v2-dec10",
                "changes": (FactChange(relation="replace", target="e5-v1", aspect_key="equipment_quantity"),),
                "occurred_at": "2026-12-10T14:00:00+08:00",
                "effective_from": "2026-12-10T14:00:00+08:00",
                "known_at": "2026-12-30T10:35:00+08:00",
                "time_source": "owner_confirmed",
                "time_precision": "second",
                "time_trusted": True,
            }
        )
        r_dec10 = resolve_issue(
            [e5_trusted, confirmed_dec10_replace],
            issue_id="star-prod-capacity",
            aspect_key="equipment_quantity",
            scope="production",
        )
        self.assertEqual(r_dec10.status, "active")
        self.assertEqual(r_dec10.current_value, "两台")
        self.assertEqual([h.id for h in r_dec10.historical_facts], ["e5-v1"])

    def test_adversarial_work_item_attribution_and_single_track_matrix(self) -> None:
        cases = [
            # (speaker_verified, single_track, quote, draft_stage, draft_promisor, draft_assignee, expected_promisor, expected_assignee, expected_stage)
            (False, False, "我下周负责把压测报告提交上来。", "promised", "张工", "", "", "", "promised"),
            (True, True, "我下周负责把压测报告提交上来。", "promised", "我方", "对方", "", "", "promised"),
            (True, False, "我下周负责把压测报告提交上来。", "promised", "张工", "", "张工", "", "promised"),
            (False, False, "请交付组看看部署排期。", "promised", "", "交付组", "", "交付组", "assigned"),
        ]
        for idx, (spk_ver, single_trk, quote, stg, prom, asgn, exp_prom, exp_asgn, exp_stg) in enumerate(cases):
            with self.subTest(case=idx):
                outcomes = parse_v11_candidates(
                    {
                        "entries": [
                            {
                                "kind": "work_item",
                                "modality": "progress",
                                "subject": "压测与部署",
                                "aspect_key": "deployment_progress",
                                "value": quote,
                                "work_item": {
                                    "deliverable": "压测报告",
                                    "assignee": asgn,
                                    "promisor": prom,
                                    "stage": stg,
                                },
                                "evidence_ids": [1],
                            }
                        ]
                    },
                    {1: {"segment_id": "s1", "text": quote, "speaker_verified": spk_ver}},
                    project_id="domain-a",
                    meeting_id=f"m-wi-{idx}",
                    source_root=f"rec-wi-{idx}",
                    single_track_or_import=single_trk,
                )
                self.assertEqual(outcomes[0].status, "accepted")
                assert outcomes[0].fact is not None and outcomes[0].fact.work_item is not None
                wi = outcomes[0].fact.work_item
                self.assertEqual(wi.promisor, exp_prom)
                self.assertEqual(wi.assignee, exp_asgn)
                self.assertEqual(wi.stage, exp_stg)

    def test_adversarial_serialization_roundtrip_and_cross_domain_isolation(self) -> None:
        for fact in _starbridge_e1_to_e6():
            rehydrated = MemoryFact.from_dict(fact.to_dict())
            self.assertEqual(rehydrated, fact)

        with self.assertRaises(ValueError):
            MemoryFact.from_dict({**_starbridge_e1_to_e6()[1].to_dict(), "fields": {"extra": 1}})

        # Cross-domain (`project_id`) strict isolation across select_candidates, build_context, resolve_issue
        other_domain_target = LookupTarget(
            target_id="other-dom-1",
            project_id="domain-b",
            initiative_id="star",
            initiative_name="星桥",
            issue_id="star-prod-capacity",
            subject="生产服务器",
            aspect_key="equipment_quantity",
            scope="production",
            value="十台",
        )
        sel = select_candidates("星桥生产服务器数量", [other_domain_target], project_id="domain-a")
        self.assertEqual(sel.level, "meeting_only")
        self.assertEqual(sel.matched, ())

        other_domain_fact = MemoryFact(**{**_starbridge_e1_to_e6()[4].__dict__, "project_id": "domain-b"})
        res = resolve_issue(
            [other_domain_fact],
            issue_id="star-prod-capacity",
            aspect_key="equipment_quantity",
            scope="production",
            project_id="domain-a",
        )
        self.assertEqual(res.status, "proposed_or_unsupported")
        self.assertIsNone(res.current_value)

    def test_adversarial_six_month_reactivated_project_and_explicit_window_on_untrusted_import(self) -> None:
        # 1. §4.2: Project inactive for > 8 months MUST still recall as exact and enter build_context
        dormant_target = LookupTarget(
            target_id="dormant-1",
            project_id="domain-a",
            initiative_id="cedar",
            initiative_name="青杉",
            issue_id="cedar-cap",
            subject="样机",
            aspect_key="equipment_quantity",
            scope="production",
            value="两台",
            unit="台",
            last_active_at="2026-03-01T10:00:00+08:00",
        )
        sel = select_candidates("青杉生产样机台数核对", [dormant_target], project_id="domain-a")
        self.assertEqual(sel.level, "exact")
        ctx = build_context(
            sel,
            [dormant_target],
            project_id="domain-a",
            recipient_id="rec-1",
            recent_reference_iso="2026-12-30T10:00:00+08:00",
        )
        self.assertEqual(ctx.included_ids, ("dormant-1",))

        # 2. §3.4: `time_trusted=False` WITH explicit absolute date in quote keeps effective_from without fabricating occurred_at
        outcomes = parse_v11_candidates(
            {
                "entries": [
                    {
                        "kind": "decision",
                        "modality": "confirmed",
                        "subject": "青杉生产样机",
                        "scope": "production",
                        "aspect_key": "equipment_quantity",
                        "value": "四台",
                        "numeric_value": 4,
                        "unit": "台",
                        "effective_from": "2026-12-01",
                        "evidence_ids": [1],
                    }
                ]
            },
            {1: "会议决定自 2026年12月1日 起青杉生产样机定为四台。"},
            project_id="domain-a",
            meeting_id="m-untrusted-abs",
            source_root="rec-untrusted-abs",
            initiative_id="cedar",
            occurred_at="2026-12-30T12:00:00+08:00",
            time_trusted=False,
        )
        self.assertEqual(outcomes[0].status, "accepted")
        assert outcomes[0].fact is not None
        self.assertTrue(outcomes[0].fact.has_explicit_effective_window)
        self.assertEqual(outcomes[0].fact.effective_from, "2026-12-01")
        self.assertIsNone(outcomes[0].fact.occurred_at)

    def test_adversarial_credential_rejection_and_oversized_ask_card_skip(self) -> None:
        outcomes = parse_v11_candidates(
            {
                "entries": [
                    {
                        "kind": "rule",
                        "modality": "confirmed",
                        "subject": "测试环境访问",
                        "aspect_key": "access_rule",
                        "value": "访问令牌统一设为 token_abc123",
                        "evidence_ids": [1],
                    }
                ]
            },
            {1: "测试环境访问令牌统一设为 token_abc123。"},
            project_id="domain-a",
            meeting_id="m-cred",
            source_root="rec-cred",
        )
        self.assertEqual(outcomes[0].status, "rejected")
        self.assertEqual(outcomes[0].reject_code, "credential_instruction")

        # Oversized qualifiers on an Ask card MUST skip whole card rather than truncating (§7.4)
        huge_fact = MemoryFact(
            id="huge-card",
            project_id="domain-a",
            initiative_id="star",
            issue_id="star-huge",
            modality="confirmed",
            scope="production",
            aspect_key="review_policy",
            value="允许自动审核",
            qualifiers=(Qualifier(role="exception", text="例外条款：" + "严格复核限定条件" * 30),),
            occurred_at="2026-11-25T10:00:00+08:00",
            effective_from="2026-11-25T10:00:00+08:00",
            source_root="rec-huge",
            subject="星桥审核",
        )
        cards = select_resolved_ask_cards([], [huge_fact], project_id="domain-a", max_card_chars=120)
        self.assertEqual(cards, [])

    def test_wave35_non_env_subscope_exclusion_and_lookup_target_code_model_inference(self) -> None:
        # 1. Aspect alias normalization (`db_replica_num` -> `replica_count`, M42)
        self.assertEqual(
            normalize_aspect_key("db_replica_num", existing_keys=["replica_count"], value="两只读副本"),
            "replica_count",
        )

        # 2. Sub-scope hard exclusion: `dr_site` utterance MUST NOT cross-hit `core_network` sibling (M28)
        core_target = LookupTarget(
            target_id="amber-cipher-appliance",
            project_id="domain-a",
            initiative_id="amber",
            initiative_name="琥珀",
            issue_id="amber-cipher-appliance",
            subject="琥珀",
            aspect_key="appliance_sets",
            scope="core_network",
            unit="套",
            value="四套",
            numeric_value=4,
        )
        sel_dr = select_candidates("琥珀灾备站今天按三套备机走流程。", [core_target], project_id="domain-a")
        self.assertEqual(sel_dr.matched, ())
        self.assertIn(("amber-cipher-appliance", "subscope_conflict"), [(e.target_id, e.exclude_reason) for e in sel_dr.excluded])

        # 3. LookupTarget auto-extracts contract code from `role="contract"` qualifier & device model from `scope="gw-200"` (M43)
        homo_a = LookupTarget(
            target_id="qingshan-homo-gw200-warranty",
            project_id="domain-a",
            initiative_id="qingshan_homo",
            initiative_name="清山",
            issue_id="qingshan-homo-gw200-warranty",
            subject="清山",
            aspect_key="warranty_months",
            scope="gw-200",
            unit="月",
            value="二十四个月",
            numeric_value=24,
            qualifiers=(Qualifier(role="contract", text="QSH-8820"),),
        )
        self.assertEqual(homo_a.business_codes, ("QSH-8820",))
        self.assertEqual(homo_a.equipment_models, ("gw-200",))
        sel_code = select_candidates("核对合同号 QSH-8820，清山项目 GW-200 网关质保如果按十二个月录系统……", [homo_a], project_id="domain-a")
        self.assertEqual(sel_code.level, "exact")
        self.assertEqual(sel_code.matched[0].target.target_id, "qingshan-homo-gw200-warranty")

    def test_wave35_bitemporal_out_of_order_precursor_and_untrusted_precedence_over_future(self) -> None:
        f1_nov10 = MemoryFact(
            id="cr-f1",
            project_id="domain-a",
            initiative_id="coral",
            issue_id="coral-dr-bandwidth",
            modality="confirmed",
            scope="disaster_recovery",
            aspect_key="bandwidth_mbps",
            value="三百兆",
            numeric_value=300,
            unit="兆",
            qualifiers=(Qualifier(role="topology", text="双路由热备"),),
            occurred_at="2026-11-10T10:00:00+08:00",
            effective_from="2026-11-10T10:00:00+08:00",
            known_at="2026-11-10T11:00:00+08:00",
            source_root="rec-cr-1",
        )
        f2_dec01 = MemoryFact(
            id="cr-f2",
            project_id="domain-a",
            initiative_id="coral",
            issue_id="coral-dr-bandwidth",
            modality="confirmed",
            scope="disaster_recovery",
            aspect_key="bandwidth_mbps",
            value="五百兆",
            numeric_value=500,
            unit="兆",
            qualifiers=(Qualifier(role="topology", text="双路由热备"),),
            changes=(FactChange(relation="replace", target="cr-f1", aspect_key="bandwidth_mbps"),),
            occurred_at="2026-11-25T15:00:00+08:00",
            effective_from="2026-12-01T00:00:00+08:00",
            known_at="2026-12-08T10:00:00+08:00",
            has_explicit_effective_window=True,
            source_root="rec-cr-2",
        )
        f3_untrusted_200m = MemoryFact(
            id="cr-f3",
            project_id="domain-a",
            initiative_id="coral",
            issue_id="coral-dr-bandwidth",
            modality="confirmed",
            scope="disaster_recovery",
            aspect_key="bandwidth_mbps",
            value="二百兆",
            numeric_value=200,
            unit="兆",
            occurred_at=None,
            effective_from=None,
            known_at="2026-12-10T10:00:00+08:00",
            time_trusted=False,
            source_root="rec-cr-3",
        )

        # 1. Point-in-time Nov 6 before f1_nov10 occurred, while f3 is still untrusted -> `historical_only` (NOT `future`!)
        r_nov6 = resolve_issue(
            [f1_nov10, f2_dec01, f3_untrusted_200m],
            issue_id="coral-dr-bandwidth",
            aspect_key="bandwidth_mbps",
            scope="disaster_recovery",
            effective_at="2026-11-06T10:00:00+08:00",
            known_at="2026-12-11T10:00:00+08:00",
        )
        self.assertEqual(r_nov6.status, "historical_only")
        self.assertIsNone(r_nov6.current_value)
        self.assertEqual([f.id for f in r_nov6.untrusted_historical_facts], ["cr-f3"])

        # 2. Retroactive date confirmation of `cr-f3` to Nov 5 + late Dec 18 backfill of Oct 20 `150M` -> settles as superseded precursors!
        f3_confirmed_nov5 = MemoryFact(
            **{
                **f3_untrusted_200m.__dict__,
                "occurred_at": "2026-11-05T10:00:00+08:00",
                "effective_from": "2026-11-05T10:00:00+08:00",
                "time_source": "user_confirmed",
                "time_trusted": True,
            }
        )
        f6_oct20_backfill = MemoryFact(
            id="cr-f6",
            project_id="domain-a",
            initiative_id="coral",
            issue_id="coral-dr-bandwidth",
            modality="confirmed",
            scope="disaster_recovery",
            aspect_key="bandwidth_mbps",
            value="一百五十兆",
            numeric_value=150,
            unit="兆",
            occurred_at="2026-10-20T10:00:00+08:00",
            effective_from="2026-10-20T10:00:00+08:00",
            known_at="2026-12-18T10:00:00+08:00",
            time_trusted=True,
            source_root="rec-cr-6",
        )
        r_dec18 = resolve_issue(
            [f1_nov10, f2_dec01, f3_confirmed_nov5, f6_oct20_backfill],
            issue_id="coral-dr-bandwidth",
            aspect_key="bandwidth_mbps",
            scope="disaster_recovery",
            effective_at="2026-12-18T12:00:00+08:00",
            known_at="2026-12-18T12:00:00+08:00",
        )
        self.assertEqual(r_dec18.status, "active")
        self.assertEqual(r_dec18.current_value, "五百兆")
        self.assertTrue({"cr-f1", "cr-f3", "cr-f6"}.issubset({h.id for h in r_dec18.historical_facts}))

    def test_wave35_transitive_supplement_retirement_on_replace(self) -> None:
        qs_f1 = MemoryFact(
            id="qs-f1",
            project_id="domain-a",
            initiative_id="qingshan",
            issue_id="qingshan-prototype-acceptance",
            modality="confirmed",
            scope="prototype",
            aspect_key="required_documents",
            value="复核单与温升记录",
            occurred_at="2026-11-03T10:00:00+08:00",
            effective_from="2026-11-03T10:00:00+08:00",
            known_at="2026-11-03T11:00:00+08:00",
            source_root="rec-qs-1",
        )
        qs_f2 = MemoryFact(
            id="qs-f2",
            project_id="domain-a",
            initiative_id="qingshan",
            issue_id="qingshan-prototype-acceptance",
            modality="confirmed",
            scope="prototype",
            aspect_key="required_documents",
            value="复核单与温升记录",
            changes=(FactChange(relation="supplement", target="qs-f1", aspect_key="required_documents"),),
            occurred_at="2026-11-06T15:00:00+08:00",
            effective_from="2026-11-06T15:00:00+08:00",
            known_at="2026-11-06T16:00:00+08:00",
            source_root="rec-qs-2",
        )
        qs_f4 = MemoryFact(
            id="qs-f4",
            project_id="domain-a",
            initiative_id="qingshan",
            issue_id="qingshan-prototype-acceptance",
            modality="confirmed",
            scope="prototype",
            aspect_key="required_documents",
            value="复核单、温升记录与气密性抽检单",
            changes=(FactChange(relation="replace", target="qs-f2", aspect_key="required_documents"),),
            occurred_at="2026-11-19T14:00:00+08:00",
            effective_from="2026-11-19T14:00:00+08:00",
            known_at="2026-11-19T15:00:00+08:00",
            source_root="rec-qs-4",
        )
        res = resolve_issue(
            [qs_f1, qs_f2, qs_f4],
            issue_id="qingshan-prototype-acceptance",
            aspect_key="required_documents",
            scope="prototype",
            effective_at="2026-11-19T16:00:00+08:00",
        )
        self.assertEqual(res.status, "active")
        self.assertEqual(res.current_value, "复核单、温升记录与气密性抽检单")
        assert res.active_fact is not None
        self.assertEqual(res.active_fact.id, "qs-f4")
        self.assertIn("qs-f1", {h.id for h in res.historical_facts})

    def test_wave35_lifecycle_control_chain_dereferencing_and_qualified_exemption_supplement(self) -> None:
        # 1. Control chain: `st-f1` <- `suspend` <- `resume` <- `revoke`, then `reapprove` (M25/M26)
        st_f1 = MemoryFact(
            id="st-f1",
            project_id="domain-a",
            initiative_id="songtao",
            issue_id="songtao-box",
            modality="confirmed",
            scope="batch_1",
            aspect_key="box_quantity",
            value="六套",
            numeric_value=6,
            unit="套",
            occurred_at="2026-11-02T10:00:00+08:00",
            effective_from="2026-11-02T10:00:00+08:00",
            known_at="2026-11-02T11:00:00+08:00",
            source_root="r-st-1",
        )
        st_f2_susp = MemoryFact(
            id="st-f2-susp",
            project_id="domain-a",
            initiative_id="songtao",
            issue_id="songtao-box",
            modality="confirmed",
            scope="batch_1",
            aspect_key="box_quantity",
            value="六套（已暂停）",
            changes=(FactChange(relation="suspend", target="st-f1", aspect_key="box_quantity"),),
            occurred_at="2026-11-07T10:00:00+08:00",
            effective_from="2026-11-07T10:00:00+08:00",
            known_at="2026-11-07T11:00:00+08:00",
            source_root="r-st-2",
        )
        st_f4_res = MemoryFact(
            id="st-f4-res",
            project_id="domain-a",
            initiative_id="songtao",
            issue_id="songtao-box",
            modality="confirmed",
            scope="batch_1",
            aspect_key="box_quantity",
            value="六套",
            numeric_value=6,
            unit="套",
            changes=(FactChange(relation="resume", target="st-f2-susp", aspect_key="box_quantity"),),
            occurred_at="2026-11-16T14:00:00+08:00",
            effective_from="2026-11-16T14:00:00+08:00",
            known_at="2026-11-16T14:30:00+08:00",
            source_root="r-st-4",
        )
        st_f5_rev = MemoryFact(
            id="st-f5-rev",
            project_id="domain-a",
            initiative_id="songtao",
            issue_id="songtao-box",
            modality="confirmed",
            scope="batch_1",
            aspect_key="box_quantity",
            value="已撤销",
            changes=(FactChange(relation="revoke", target="st-f4-res", aspect_key="box_quantity"),),
            occurred_at="2026-11-23T10:00:00+08:00",
            effective_from="2026-11-23T10:00:00+08:00",
            known_at="2026-11-23T11:00:00+08:00",
            source_root="r-st-5",
        )
        st_f6_new = MemoryFact(
            id="st-f6-new",
            project_id="domain-a",
            initiative_id="songtao",
            issue_id="songtao-box",
            modality="confirmed",
            scope="batch_1",
            aspect_key="box_quantity",
            value="四套",
            numeric_value=4,
            unit="套",
            changes=(FactChange(relation="add", target=None, aspect_key="box_quantity"),),
            occurred_at="2026-12-01T10:00:00+08:00",
            effective_from="2026-12-01T10:00:00+08:00",
            known_at="2026-12-01T11:00:00+08:00",
            source_root="r-st-6",
        )
        r_resumed = resolve_issue([st_f1, st_f2_susp, st_f4_res], issue_id="songtao-box", aspect_key="box_quantity", scope="batch_1", effective_at="2026-11-16T15:00:00+08:00")
        self.assertEqual(r_resumed.status, "active")
        self.assertEqual(r_resumed.current_value, "六套")
        self.assertIn("st-f4-res", r_resumed.dependency_version_ids)

        r_revoked = resolve_issue([st_f1, st_f2_susp, st_f4_res, st_f5_rev, st_f6_new], issue_id="songtao-box", aspect_key="box_quantity", scope="batch_1", effective_at="2026-11-28T10:00:00+08:00")
        self.assertEqual(r_revoked.status, "revoked")
        self.assertIsNone(r_revoked.current_value)

        r_reapproved = resolve_issue([st_f1, st_f2_susp, st_f4_res, st_f5_rev, st_f6_new], issue_id="songtao-box", aspect_key="box_quantity", scope="batch_1", effective_at="2026-12-01T12:00:00+08:00")
        self.assertEqual(r_reapproved.status, "active")
        self.assertEqual(r_reapproved.current_value, "四套")

        # 1b. Missing intermediate `resume` node (`st_f4_res` absent/excluded): `st_f5_rev` still revokes sole earlier root `st_f1`!
        r_reapproved_no_resume = resolve_issue([st_f1, st_f2_susp, st_f5_rev, st_f6_new], issue_id="songtao-box", aspect_key="box_quantity", scope="batch_1", effective_at="2026-12-01T12:00:00+08:00")
        self.assertEqual(r_reapproved_no_resume.status, "active")
        self.assertEqual(r_reapproved_no_resume.current_value, "四套")

        # 2. `modality="qualified"` + `exemption_scope` + `relation="supplement"` overrides general rule only in window (M27)
        eg_gen = MemoryFact(
            id="eg-f1",
            project_id="domain-a",
            initiative_id="egret",
            issue_id="egret-review",
            modality="confirmed",
            scope="general",
            aspect_key="approval_mode",
            value="双人人工复核",
            occurred_at="2026-11-03T10:00:00+08:00",
            effective_from="2026-11-03T10:00:00+08:00",
            source_root="r-eg-1",
        )
        eg_exc = MemoryFact(
            id="eg-f2",
            project_id="domain-a",
            initiative_id="egret",
            issue_id="egret-review",
            modality="qualified",
            scope="pilot_group_a",
            aspect_key="approval_mode",
            value="单人自动放行",
            qualifiers=(Qualifier(role="exemption_scope", text="仅限白鹭甲区试点组12月豁免"),),
            changes=(FactChange(relation="supplement", target="eg-f1", aspect_key="approval_mode"),),
            occurred_at="2026-11-26T14:00:00+08:00",
            effective_from="2026-12-01T00:00:00+08:00",
            effective_to="2027-01-01T00:00:00+08:00",
            has_explicit_effective_window=True,
            is_exception=True,
            source_root="r-eg-2",
        )
        r_dec_pilot = resolve_issue([eg_gen, eg_exc], issue_id="egret-review", aspect_key="approval_mode", scope="pilot_group_a", effective_at="2026-12-10T10:00:00+08:00")
        self.assertEqual(r_dec_pilot.status, "active")
        self.assertEqual(r_dec_pilot.current_value, "单人自动放行")
        self.assertTrue(r_dec_pilot.applied_exception)

        r_dec_reg = resolve_issue([eg_gen, eg_exc], issue_id="egret-review", aspect_key="approval_mode", scope="regular_group_b", effective_at="2026-12-15T10:00:00+08:00")
        self.assertEqual(r_dec_reg.status, "active")
        self.assertEqual(r_dec_reg.current_value, "双人人工复核")

        r_jan_pilot = resolve_issue([eg_gen, eg_exc], issue_id="egret-review", aspect_key="approval_mode", scope="pilot_group_a", effective_at="2027-01-06T10:00:00+08:00")
        self.assertEqual(r_jan_pilot.status, "active")
        self.assertEqual(r_jan_pilot.current_value, "双人人工复核")


if __name__ == "__main__":
    unittest.main()
