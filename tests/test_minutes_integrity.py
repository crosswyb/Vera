"""Behavioral probes using isolated synthetic data; never load local meetings or external models."""

from copy import deepcopy
import sqlite3
from unittest import TestCase

from live.meeting_references import has_local_material
from live.minutes_pipeline import generate
from live.minutes_service import apply_events, init, render, verified_cards
from live.store import LiveError, encode
from tests.test_minutes_pipeline import segments


class MinutesIntegrity(TestCase):
    def db(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        init(db)
        return db

    def test_semantic_outbound_boundaries_nested_and_empty_mark(self):
        for marked in (
            {"kind": "vault_passage"},
            {"vault_lineage": {}},
            {"vault_id": "v"},
            {"kind": "vault_derived"},
        ):
            for value in (marked, {"batch": [{"replay": marked}]}):
                self.assertTrue(has_local_material(value))
        self.assertFalse(has_local_material({"text": "我在讨论 Obsidian"}))

    def test_unfamiliar_schema_rejected_before_mutation(self):
        db = self.db()
        db.execute("UPDATE wb_minutes_schema SET version=9")
        with self.assertRaises(LiveError):
            init(db)
        self.assertEqual(
            9, db.execute("SELECT version FROM wb_minutes_schema").fetchone()[0]
        )

    def test_split_only_definite_outcome_reuses_completed_pages(self):
        proposed = []
        saved = {}
        source = segments(6)

        def response(system, data, contract, validate, **kw):
            ids = [s["span"] for s in data["segments"]]
            proposed.append(ids)
            if len(ids) > 2:
                raise ValueError("received but incomplete coverage")
            return validate(contract.model_validate({"coverage": ids, "claims": []}))

        w = {
            "segments": source,
            "meeting": {"id": "meeting", "title": "synthetic"},
            "load_page": lambda *k: saved.get(k),
            "save_page": lambda p, i, c: saved.__setitem__((p, i), c),
        }
        first = generate(response, w)
        self.assertGreater(len(proposed), 2)
        self.assertEqual(6, first["coverage"]["review"])
        again = generate(
            lambda *a, **k: self.fail("completed page made another call"), w
        )
        self.assertEqual(0, again["coverage"]["requests"])
        with self.assertRaises(TimeoutError):
            generate(
                lambda *a, **k: (_ for _ in ()).throw(TimeoutError("unknown")),
                {"segments": source, "meeting": w["meeting"]},
            )

    def test_named_speaker_not_delegatee_reassign_undo_range(self):
        db = self.db()
        m = {"id": "m", "project_id": "p"}
        facts = [
            {
                "id": "f",
                "fields": {"deliverable": "交材料"},
                "kind": "action",
                "roles": {},
                "source_refs": [
                    {"quote": "你牵头，明天交材料。", "relation": "direct"},
                    {"quote": "我来交材料。", "relation": "direct"},
                ],
            }
        ]

        def event(i, action, **details):
            db.execute(
                "INSERT INTO wb_minutes_edit VALUES (?,?,?,?,?,?,?,?,?)",
                ("p", "m", str(i), "owner", "r", action, i, encode(details), 0),
            )

        def view():
            return apply_events(db, m, "r", deepcopy(facts), "owner")[0]

        event(1, "confirm", field="speaker", fact_id="f", value="本人", source_index=0)
        self.assertEqual({}, view()["roles"])
        event(2, "confirm", field="speaker", fact_id="f", value="本人", source_index=1)
        self.assertEqual({"accepted": "本人"}, view()["roles"])
        event(3, "confirm", field="speaker", fact_id="f", value="甲", source_index=1)
        self.assertEqual({"accepted": "甲"}, view()["roles"])
        event(4, "undo", target_event="3")
        self.assertEqual({"accepted": "本人"}, view()["roles"])
        event(5, "undo", target_event="2")
        self.assertEqual({}, view()["roles"])

    def test_shareable_markdown_escapes_embeds_and_omits_private_roles(self):
        fact = dict(
            id="f",
            text="![[私页]] <note>",
            fields={},
            roles={"lead": "本人"},
            source_refs=[],
            status="assigned",
        )
        p = {
            "revision": 1,
            "title": "# 标题",
            "sections": {"actions": [fact], "personal": [{"text": "秘密"}]},
        }
        doc = render(p)
        self.assertNotIn("![[", doc)
        self.assertNotIn("<note>", doc)
        self.assertNotIn("秘密", doc)
        self.assertNotIn("牵头：本人", doc)
        self.assertIn("私页", doc)

    def test_verification_joins_only_current_public_nonpersonal_evidence(self):
        seg = segments(1)[0]
        base = dict(
            project_id="p",
            meeting_id="m",
            version=1,
            generation=1,
            id="q",
            state="completed",
            evidence_need="public",
            detection_context="meeting",
            answer_context="no_memory",
            title="问题",
            source_refs=[dict(segment_id=seg["id"], revision=1)],
            result=dict(
                evidence_status="supported",
                brief={"short_answer": "核对过"},
                sources=[
                    dict(
                        url="https://example.org/rules",
                        title="发布页",
                        retrieved_at="2026-12-23T01:02:03Z",
                        content_hash="A" * 64,
                        read_status="read",
                    )
                ],
            ),
        )
        issues = [
            base,
            {**base, "id": "memory", "memory_used": True},
            {**base, "id": "old", "basis_stale": True},
            {
                **base,
                "id": "absent",
                "result": {
                    "evidence_status": "supported",
                    "brief": {"short_answer": "无源断言"},
                },
            },
        ]

        class App:
            def _items(self, *args):
                return issues

        rows = verified_cards(App(), None, {"project_id": "p", "id": "m"}, [seg])
        self.assertEqual(2, len(rows))
        self.assertEqual({"stated", "disputed"}, {r["status"] for r in rows})
        self.assertNotIn("无源断言", str(rows))

    def test_long_distance_resolution_scans_every_page_and_ambiguous_is_not_a_match(
        self,
    ):
        from live.minutes_pipeline import catalog, threads, bind, Quote

        source = segments(37)
        c = catalog(source)

        def fact(i):
            ref = bind(Quote(span=i, quote=c[i]["text"]), c, {i})
            return {
                "id": f"f{i}",
                "kind": "action",
                "topic": str(i),
                "text": c[i]["text"],
                "source_refs": [ref],
                "fields": {"scope": "区甲"},
                "roles": {},
                "linkage": "independent",
                "status": "assigned",
                "mentions": 1,
            }

        for predecessors in ({1}, {1, 22}):
            fs = [fact(i) for i in range(1, 38)]
            fs[-1]["linkage"] = "cancellation"
            viewed = set()

            def model(label, instr, d, contract, validate):
                edges = []
                for item in d["earlier"]:
                    sid = item["raw_ids"][0]
                    viewed.add(sid)
                    if sid in predecessors:
                        edges.append(
                            {
                                "item": item["item"],
                                "relation": "cancellation",
                                "proof": [
                                    {"span": sid, "quote": c[sid]["text"]},
                                    {"span": 37, "quote": c[37]["text"]},
                                ],
                            }
                        )
                return validate(contract.model_validate({"edges": edges}))

            threads(fs, c, model)
            self.assertEqual(set(range(1, 37)), viewed)
            if len(predecessors) == 1:
                self.assertEqual("superseded", fs[0]["status"])
                self.assertEqual("cancelled", fs[-1]["status"])
            else:
                self.assertEqual("assigned", fs[0]["status"])
                self.assertEqual("disputed", fs[-1]["status"])
                self.assertEqual({"f1", "f22"}, set(fs[-1]["possible_predecessors"]))

    def test_later_conflicting_dates_keep_their_order_and_then_earlier_support(self):
        from live.minutes_pipeline import catalog, Claim, Verdict, make_facts

        ss = segments(3)
        dates = ["本周五", "周一", "本周五"]
        for seg, date in zip(ss, dates, strict=True):
            seg["text"] = f"交付日期是{date}。"
        cs = catalog(ss)
        claims, verdicts = [], []
        for spans in ([1], [2, 3]):
            refs = [{"span": i, "quote": dates[i - 1]} for i in spans]
            claims.append(Claim(
                kind="decision", text="交付", topic="交付", refs=refs,
                fields=[{"field": "due", "value": ref["quote"], "refs": [ref]} for ref in refs],
            ))
            verdicts.append((Verdict(
                candidate=len(claims), disposition="retain", supported_fields=["due"],
                supported_text="交付", verified_state="stated", evidence=refs,
            ), set(spans)))

        row, = make_facts(claims, verdicts, cs, "m")
        self.assertNotIn("due", row["fields"])
        self.assertEqual(
            [("周一", [ss[1]["id"]]), ("本周五", [ss[2]["id"], ss[0]["id"]])],
            [(v["value"], [r["segment_id"] for r in v["source_refs"]]) for v in row["variants"]["due"]],
        )

    def test_multiple_numeric_offers_remain_separate_until_human_choice(self):
        from live.minutes_pipeline import catalog, Claim, Verdict, make_facts

        ss = segments(2)
        ss[0]["text"] = "交付100箱。"
        ss[1]["text"] = "交付120箱。"
        cs = catalog(ss)
        q = [{"span": i, "quote": cs[i]["text"]} for i in (1, 2)]
        claim = Claim(
            kind="action",
            text="交付",
            topic="交付",
            refs=q,
            fields=[
                {"field": "quantity", "value": n, "refs": [r]}
                for n, r in zip(["100箱", "120箱"], q)
            ],
        )
        verdict = Verdict(
            candidate=1,
            disposition="retain",
            supported_fields=["quantity"],
            supported_text="交付",
            verified_state="disputed",
            evidence=q,
        )
        row = make_facts([claim], [(verdict, {1, 2})], cs, "m")[0]
        self.assertNotIn("quantity", row["fields"])
        self.assertEqual(
            ["100箱", "120箱"], [c["value"] for c in row["variants"]["quantity"]]
        )
        db = self.db()
        m = {"id": "m", "project_id": "p"}
        for i, (action, extra) in enumerate(
            [
                ("choose_variant", {"variant_index": 1}),
                ("keep_variants", {}),
                ("undo", {"target_event": "1"}),
            ]
        ):
            event = {"field": "quantity", "fact_id": row["id"], **extra}
            db.execute(
                "INSERT INTO wb_minutes_edit VALUES(?,?,?,?,?,?,?,?,?)",
                ("p", "m", str(i), "u", "r", action, i, encode(event), 0),
            )
            pr = apply_events(db, m, "r", [deepcopy(row)], "u")[0]
            if action == "keep_variants":
                self.assertNotIn("quantity", pr["fields"])
            else:
                self.assertEqual("120箱", pr["fields"]["quantity"])

    def test_direction_and_suggested_assignments_do_not_become_personal_commitments(
        self,
    ):
        from live.minutes_pipeline import permitted_role

        def has(raw, name="甲", field="lead"):
            return permitted_role(
                field,
                name,
                [
                    {
                        "quote": raw,
                        "relation": "direct",
                        "disputed": False,
                        "role_context": raw,
                    }
                ],
            )

        for raw in (
            "建议让甲负责。",
            "据说甲牵头。",
            "不是甲负责。",
            "甲负责吗？",
            "让甲负责这个说法没被同意。",
            "请王甲负责。",
        ):
            self.assertFalse(has(raw), raw)
        self.assertTrue(has("让甲负责。"))
        self.assertTrue(has("这项工作由甲牵头。"))
        self.assertTrue(has("甲牵头，乙协助。", "乙", "assist"))

    def test_fact_lineage_preserves_only_unique_identical_evidence_and_scope(self):
        from live.minutes_service import carry_compatible

        db = self.db()
        m = {"project_id": "p", "id": "m"}
        prior = {
            "id": "f-prior",
            "kind": "action",
            "fields": {"scope": "甲区", "deliverable": "交草案"},
            "source_refs": [
                {
                    "segment_id": "s",
                    "revision": 1,
                    "quote": "交草案",
                    "start": 0,
                    "end": 3,
                    "relation": "direct",
                }
            ],
        }
        db.execute(
            "INSERT INTO wb_minutes_fact VALUES(?,?,?,?,?,?)",
            ("p", "m", "old", "f-prior", 0, encode(prior)),
        )
        for label, edit in [
            ("same", lambda f: f.update(id="f-reworded")),
            ("changed", lambda f: f["source_refs"][0].update(revision=2)),
            ("scope", lambda f: f["fields"].update(scope="乙区")),
        ]:
            f = deepcopy(prior)
            edit(f)
            carry_compatible(db, m, "old", label, [f])
            if label == "same":
                self.assertEqual("f-prior", f["id"])
                self.assertFalse(f.get("requires_rebind"))
            else:
                self.assertNotEqual("f-prior", f["id"])
                self.assertTrue(f["requires_rebind"])
                self.assertEqual(["f-prior"], f["possible_ancestors"])
        group = [deepcopy(prior), dict(deepcopy(prior), id="f-second")]
        carry_compatible(db, m, "old", "split", group)
        self.assertEqual(2, len(set(f["id"] for f in group)))
        for f in group:
            self.assertTrue(f["requires_rebind"])
            self.assertNotEqual("f-prior", f["id"])

    def test_single_span_output_limit_uses_disjoint_field_pages_or_reports_incomplete(
        self,
    ):
        from live.output_validation import OutputValidationError
        from live.minutes_pipeline import IncompleteSlice

        fields = []

        def response(_system, data, contract, validate, **_kwargs):
            if "field_window" not in data:
                raise OutputValidationError(
                    [{"code": "output_token_limit"}], terminal=True
                )
            fields.extend(data["field_window"])
            return validate(contract.model_validate({"coverage": [1], "claims": []}))

        work = {"meeting": {"id": "m", "title": "合成"}, "segments": segments(1)}
        good = generate(response, work)
        self.assertEqual(1, good["coverage"]["extract"])
        self.assertEqual(1, good["coverage"]["review"])
        self.assertEqual(2, fields.count("due"))
        with self.assertRaises(IncompleteSlice) as x:
            generate(
                lambda *a, **kw: (_ for _ in ()).throw(
                    OutputValidationError(
                        [{"code": "output_token_limit"}], terminal=True
                    )
                ),
                work,
            )
        self.assertEqual("extract", x.exception.phase)
        self.assertEqual([1], x.exception.spans)
