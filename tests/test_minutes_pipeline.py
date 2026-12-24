from unittest import TestCase
from live.minutes_pipeline import ScanPage, generate, occurrences


def segments(n):
    return [
        {
            "id": f"s{i}",
            "revision": 1,
            "text": f"独立话题{i}。",
            "source": "file",
            "capture_epoch": "e1",
            "audio_start_ms": i * 1000,
            "audio_end_ms": i * 1000 + 700,
        }
        for i in range(n)
    ]


class PipelineTests(TestCase):
    def test_all_100_facts_14_refs_after_two_passes(self):
        segs = segments(25)
        source = [{"span": i + 1, "quote": s["text"]} for i, s in enumerate(segs)]
        kinds = ["discussion", "decision", "action", "question"]

        def model(system, data, contract, validate, **kw):
            if contract is ScanPage:
                records = []
                for i, s in enumerate(segs):
                    for kind in kinds:
                        qs = [source[(i + j) % len(segs)] for j in range(14)]
                        records.append(
                            {
                                "kind": kind,
                                "text": s["text"],
                                "topic": f"{kind}-{i}",
                                "refs": qs,
                                "fields": [],
                            }
                        )
                return validate(
                    contract.model_validate(
                        {"coverage": list(range(1, 26)), "claims": records}
                    )
                )
            vv = [
                {
                    "candidate": c["candidate"],
                    "disposition": "retain",
                    "supported_fields": [],
                    "supported_text": c["text"],
                    "verified_state": "stated",
                    "evidence": c["refs"],
                }
                for c in data["candidates"]
            ]
            return validate(contract.model_validate({"verdicts": vv}))

        r = generate(
            model, {"meeting": {"id": "m", "title": "合成评测"}, "segments": segs}
        )
        self.assertEqual(
            [sum(f["kind"] == k for f in r["facts"]) for k in kinds], [25] * 4
        )
        self.assertEqual(len(r["facts"][0]["source_refs"]), 14)
        self.assertEqual(
            [r["coverage"][k] for k in ("extract", "review", "expected")], [25] * 3
        )

    def test_second_pass_revisits_segment90_and_does_not_assign_you(self):
        ss = segments(181)
        ss[89]["text"] = "你牵头，下周交方案。"
        visited = {"extract": set(), "review": set()}

        def model(system, data, contract, validate, **kw):
            if contract is ScanPage:
                visited[data["pass"]].update(i["span"] for i in data["segments"])
                item = next(
                    (s for s in data["segments"] if s["text"] == ss[89]["text"]), None
                )
                claim = []
                if data["pass"] == "review" and item:
                    refs = [{"span": item["span"], "quote": item["text"]}]
                    claim = [
                        {
                            "kind": "action",
                            "text": "张三下周交方案",
                            "topic": "方案",
                            "state": "assigned",
                            "fields": [
                                {"field": "lead", "value": "张三", "refs": refs},
                                {"field": "due", "value": "下周", "refs": refs},
                                {
                                    "field": "deliverable",
                                    "value": "交方案",
                                    "refs": refs,
                                },
                            ],
                            "refs": refs,
                        }
                    ]
                return validate(
                    contract.model_validate(
                        {
                            "coverage": [x["span"] for x in data["segments"]],
                            "claims": claim,
                        }
                    )
                )
            return validate(
                contract.model_validate(
                    {
                        "verdicts": [
                            {
                                "candidate": 1,
                                "disposition": "retain",
                                "supported_fields": ["lead", "due", "deliverable"],
                                "supported_text": "张三下周交方案",
                                "verified_state": "assigned",
                                "evidence": data["candidates"][0]["refs"],
                            }
                        ]
                    }
                )
            )

        r = generate(model, {"meeting": {"id": "m", "title": "合成"}, "segments": ss})
        self.assertEqual(visited["review"], visited["extract"])
        self.assertEqual(len(visited["extract"]), 181)
        self.assertEqual(len(r["facts"]), 1)
        f = r["facts"][0]
        self.assertEqual(f["roles"], {})
        self.assertEqual(f["fields"]["due"], "下周")
        self.assertNotIn("张三", f["text"])
        self.assertEqual(f["source_refs"][0]["segment_id"], "s89")

    def test_partial_or_fabricated_evidence_never_publish(self):
        ss = segments(3)
        for mode in ("missing", "invented", "cursor"):

            def model(system, data, contract, validate, **kw):
                ref = {"span": 1, "quote": "不在原文"}
                return validate(
                    contract.model_validate(
                        {
                            "coverage": [1] if mode == "missing" else [1, 2, 3],
                            "claims": [
                                {
                                    "kind": "decision",
                                    "topic": "假",
                                    "text": "假",
                                    "refs": [ref],
                                }
                            ]
                            if mode == "invented"
                            else [],
                            "more": mode == "cursor",
                            "continuation": "no-progress",
                        }
                    )
                )

            with self.subTest(mode=mode), self.assertRaises(ValueError):
                generate(
                    model, {"meeting": {"id": "m", "title": "合成"}, "segments": ss}
                )

    def test_double_track_short_echo_is_one_expression(self):
        rows = [
            {
                "segment_id": i,
                "relation": rel,
                "disputed": False,
                "epoch": "A",
                "source": src,
                "start_ms": t,
                "end_ms": t + 500,
                "quote": "先验证",
            }
            for i, src, t, rel in [
                ("a", "microphone", 0, "direct"),
                ("b", "system", 10, "direct"),
                ("c", "microphone", 2100, "repeat"),
                ("d", "microphone", 5300, "reported"),
                ("e", "system", 7000, "contradicts"),
            ]
        ]
        self.assertEqual(occurrences(rows), 2)
