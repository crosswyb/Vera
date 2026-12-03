"""Contract tests for local consolidation of meeting learning leads."""

import unittest
from copy import deepcopy

from live.business_memory import _canonical
from live.memory_learning_quality import group_learning_topics


def nomination(position, *, subject="星桥项目", key="交付口径", aliases=(), scope="",
               kind="rule", origin="collect"):
    segment_id = f"transcript-{position}"
    return {
        "draft": {"kind": kind, "subject": subject, "key": key, "aliases": list(aliases),
                  "scope": scope, "text": f"第 {position} 段提供的交付线索。"},
        "outcome": "pending",
        "origins": [origin],
        "evidence_anchors": [["transcript", segment_id, 0, 16]],
        "segment_ids": [segment_id],
        "manual_anchors": [],
    }


class LearningTopicsTest(unittest.TestCase):
    def group(self, *leads):
        return group_learning_topics(leads, normalize=_canonical)

    def test_distant_normalized_leads_preserve_drafts_and_all_source_anchors(self):
        opening = nomination(2, subject="星桥 FDE", origin="collect_summary")
        middle = nomination(47, subject="星桥-FDE")
        closing = nomination(83, subject="星桥 ＦＤＥ", origin="collect_manual")
        revision = ["minutes", "reviewed-minutes", 0, 18]
        closing["evidence_anchors"].extend([revision, opening["evidence_anchors"][0]])
        closing["manual_anchors"] = ["reviewed-minutes"]
        duplicate = deepcopy(middle)
        duplicate["evidence_anchors"].append(["transcript", "transcript-47", 18, 36])

        topics = self.group(opening, middle, closing, duplicate)

        self.assertEqual(len(topics), 1)
        topic = topics[0]
        self.assertEqual(topic["draft"], opening["draft"])
        self.assertEqual(topic["topic_hints"], [lead["draft"] for lead in (opening, middle, closing)])
        self.assertEqual(topic["segment_ids"], ["transcript-2", "transcript-47", "transcript-83"])
        self.assertEqual(topic["manual_anchors"], ["reviewed-minutes"])
        self.assertEqual(topic["origins"], ["collect_summary", "collect", "collect_manual"])
        self.assertEqual(topic["evidence_anchors"], [
            ("transcript", "transcript-2", 0, 16),
            ("transcript", "transcript-47", 0, 16),
            ("transcript", "transcript-83", 0, 16),
            tuple(revision),
            ("transcript", "transcript-47", 18, 36),
        ])

    def test_direct_alias_can_group_independently_reviewable_kinds(self):
        decision = nomination(6, aliases=("交付准则",))
        verification = nomination(81, key="交付准则", kind="verification")

        self.assertEqual(self.group(decision, verification)[0]["topic_hints"], [
            decision["draft"], verification["draft"],
        ])

    def test_unrelated_subjects_or_keys_cannot_merge_via_shared_object_alias(self):
        base = nomination(1, aliases=("星桥", "南岬项目"))
        other_subject = nomination(15, subject="南岬项目")
        other_topic = nomination(25, key="预算审批", aliases=("星桥",))

        self.assertEqual(len(self.group(base, other_subject, other_topic)), 3)

    def test_known_incompatible_scopes_keep_unscoped_bridge_separate_in_any_order(self):
        pilot = nomination(10, scope="仅适用试点环境")
        production = nomination(20, scope="仅适用生产环境")
        unscoped = nomination(30)

        for leads in ((pilot, unscoped, production), (production, pilot, unscoped),
                      (unscoped, production, pilot)):
            with self.subTest(leads=leads):
                self.assertEqual([topic["topic_hints"] for topic in self.group(*leads)],
                                 [[lead["draft"]] for lead in leads])

    def test_nonambiguous_empty_scope_groups_with_one_known_scope(self):
        general = nomination(1)
        explicit = nomination(70, scope="仅适用试点环境")

        self.assertEqual(len(self.group(general, explicit)), 1)

    def test_scope_comparison_preserves_relational_operators(self):
        lower = nomination(10, scope="温度 < 70 ℃")
        same_lower = nomination(42, scope="温度 ＜ 70 ℃")
        upper = nomination(70, scope="温度 > 70 ℃")

        self.assertEqual([topic["topic_hints"] for topic in self.group(lower, same_lower, upper)], [
            [lower["draft"], same_lower["draft"]],
            [upper["draft"]],
        ])

    def test_alias_chain_cannot_combine_otherwise_independent_topics(self):
        start = nomination(1, key="交付口径", aliases=("交付准则",))
        bridge = nomination(2, key="交付准则", aliases=("验收办法",))
        end = nomination(3, key="验收办法")

        self.assertEqual(len(self.group(start, bridge, end)), 3)

    def test_overlapping_evidence_cannot_supply_topic_identity(self):
        base = nomination(1)
        other_topic = nomination(1, key="预算审批")
        unstated_key = nomination(1, key="")
        unstated_subject = nomination(1, subject="")

        self.assertEqual(len(self.group(base, other_topic, unstated_key, unstated_subject)), 4)

    def test_grouping_does_not_mutate_or_share_mutable_input(self):
        candidates = [nomination(1), nomination(2)]
        snapshot = deepcopy(candidates)

        grouped = self.group(*candidates)
        grouped[0]["topic_hints"][0]["aliases"].append("后来修改")
        grouped[0]["segment_ids"].append("another-segment")

        self.assertEqual(candidates, snapshot)
